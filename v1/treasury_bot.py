#!/usr/bin/env python3
"""Казначей v1 — «кэш в TMON на ночь».

Схема:
  покупка TMON на свободный остаток 21:00 (retry 21:30) — после всех клирингов дня;
  продажа всего 09:15 (крон treasury-sell) — деньги свободны к старту входа сетки
  (тот же общий счёт). TMON торгуется с 09:00 МСК — Market-продажа в 09:15 исполняется.
  11:20 — страховочная продажа (если 09:15 упала/не исполнилась).

Защита от конфликта с другими роботами на ОБЩЕМ счёте:
  заявка считается так, чтобы после неё остаток покрывал стартовую маржу и ГО фьючерсов
  (условие брокера, код 30049), плюс запас 1%.

Режимы: buy | sell | safety | status | plan
  buy/sell/safety — реальные сделки. status/plan — только чтение (plan считает Qty без заявки).

Логика дохода: TMON начисляет доход за каждый день владения (~0.02%/ночь, вкл. выходные).
Покупка в пятницу 21:00 => владение СБ+ВС+ночь на ПН (3 ночи дохода).

Секреты НЕ хранятся в коде. Порядок поиска: переменные окружения, затем
`v1/secrets.local.json` (в .gitignore). Ключи: TINVEST_TOKEN, TG_BOT_TOKEN,
TG_CHAT_ID, TREASURY_ACCOUNT_ID.
"""
import json, os, sys, time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import tinvest_api as ta

FIGI_TMON = "TCS70A106DL2"   # TMON@ «Денежный рынок», lot=1 пай
SECRETS_FILE = os.path.join(ROOT, "secrets.local.json")

# v1.9 (01.12, решение владельца): qty = (свободные − старт.маржа − 1%) ÷ ask.
# Вычитаем и маржу, и запас 1% от свободных: free 683 163,64 − маржа 4 867,81 − 1% 6 831,64
# = 671 464,19 ÷ 168,82 = 3977 паёв; остаток после сделки 11 766,50 ₽ ≥ маржи.
OUT = os.path.join(ROOT, "out")
STATE = os.path.join(OUT, "state.json")
JOURNAL = os.path.join(OUT, "treasury_journal.jsonl")


def secret(name: str, default: str = "") -> str:
    """Значение секрета: env → secrets.local.json → default."""
    val = os.environ.get(name)
    if val:
        return val
    if os.path.exists(SECRETS_FILE):
        try:
            val = json.load(open(SECRETS_FILE, encoding="utf-8")).get(name)
            if val:
                return str(val)
        except Exception as e:
            print(f"⚠️ Казначей: не читается {SECRETS_FILE} ({type(e).__name__}: {e})")
    return default


ACC = secret("TREASURY_ACCOUNT_ID")


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_state() -> dict:
    if os.path.exists(STATE):
        try:
            return json.load(open(STATE, encoding="utf-8"))
        except Exception:
            pass
    return {"held": False, "lots": 0, "buy_price": 0.0, "buy_sum": 0.0,
            "bought_at": None, "bought_tag": ""}


def save_state(s: dict):
    os.makedirs(OUT, exist_ok=True)
    tmp = STATE + ".tmp"
    json.dump(s, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    os.replace(tmp, STATE)


def journal(rec: dict):
    os.makedirs(OUT, exist_ok=True)
    rec["ts"] = now_iso()
    with open(JOURNAL, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def api():
    token = secret("TINVEST_TOKEN")
    if not token:
        raise SystemExit("⛔ Казначей: не задан TINVEST_TOKEN (env или v1/secrets.local.json)")
    if not ACC:
        raise SystemExit("⛔ Казначей: не задан TREASURY_ACCOUNT_ID (env или v1/secrets.local.json)")
    a = ta.TInvestAPI(token=token, sandbox=False)
    a.account_id = ACC
    return a


def rub_money(a) -> float:
    d = a._request(ta.SERVICE_OPER, "GetPositions", {"accountId": ACC})
    for m in d.get("money", []):
        if m.get("currency") == "rub":
            return ta._money(m)
    return 0.0


def blocked_rub(a) -> float:
    """Заблокированные рубли (GetWithdrawLimits.blocked): резерв брокера под позиции
    других роботов на общем счёте (сетка/Вектор/ГЕРМАН). v1.10: входит в формулу входа —
    03.12 заявка 3966 (без учёта blocked) дала 30049 при blocked=14 301,57."""
    d = a._request(ta.SERVICE_OPER, "GetWithdrawLimits", {"accountId": ACC})
    for m in d.get("money", []):
        if m.get("currency") == "rub":
            b = m.get("blocked")
            if b:
                return ta._money(b)
            return 0.0
    return 0.0


def go_futures(a) -> float:
    """ГО фьючерсов по счёту: |guaranteeForFutures| из GetMarginAttributes.
    v1.11: критичный резерв для прохода заявки — 04.12 заявка 3905 дала остаток
    11 643 < маржа 4 881 + ГО 9 463 → 30049; 3871 (остаток 17 353) прошла.
    Верифицировано 5/5 на отказах 03-04.12: условие = остаток ≥ маржа + |ГО|."""
    d = a._request(ta.SERVICE_USERS, "GetMarginAttributes", {"accountId": ACC})
    g = d.get("guaranteeForFutures")
    if g:
        return abs(ta._money(g))
    return 0.0


def tmon_pos(a) -> float:
    d = a._request(ta.SERVICE_OPER, "GetPositions", {"accountId": ACC})
    for s in d.get("securities", []):
        if (s.get("figi") or "").upper() == FIGI_TMON:
            bal = s.get("balance")
            return ta._money(bal) if isinstance(bal, dict) else float(bal or 0)
    return 0.0


def margin_start(a) -> float:
    d = a._request(ta.SERVICE_USERS, "GetMarginAttributes", {"accountId": ACC})
    return ta._money(d.get("startingMargin"))


def last_price(a) -> float:
    """Текущая цена TMON через MarketDataService.GetLastPrices."""
    d = a._request(ta.SERVICE_MARKET, "GetLastPrices", {"figi": [FIGI_TMON]})
    for p in d.get("lastPrices", []):
        pr = ta._money(p.get("price"))
        if pr > 0:
            return pr
    return 0.0


def ask_price(a) -> float:
    """Лучшая цена предложения (ask) TMON через стакан GetOrderBook.

    Рыночная заявка Buy исполняется именно по ask — расчёт qty обязан брать эту цену,
    иначе на тонком рынке вечером спред съедает буфер и брокер даёт 30049 (остаток < маржи).
    Возвращает 0.0, если стакана нет (рынок закрыт / нет ликвидности) — вход тогда пропускается.
    """
    try:
        d = a._request(ta.SERVICE_MARKET, "GetOrderBook", {"figi": FIGI_TMON, "depth": 1})
        # ВНИМАНИЕ: T-Invest отдаёт обе стороны как "bids"/"asks" — поля "offers" в ответе НЕТ.
        # Баг 01.12: читал "offers" → всегда пусто → вход пропускался (пропущены 3 входа).
        off = d.get("asks") or d.get("offers") or []
        if off:
            return ta._money(off[0].get("price"))
    except Exception as e:
        print(f"⚠️ Казначей: стакан TMON недоступен ({type(e).__name__}: {e})")
    return 0.0


def safe_order(a, lots: int, op: str):
    try:
        r = a.post_order(FIGI_TMON, lots, op, "Market")
        return r
    except Exception as e:
        print(f"заявка {op} {lots} TMON не исполнилась: {e}")
        return None


def fact_price(a, op: str, minutes: int = 10) -> float:
    """Фактическая средняя цена исполнения из операций брокера (не TP/SL).

    v1.13 (15.12): FIGI передаём явно — get_figi ищет только фьючерсы и для TMON
    возвращает None, из-за чего цена продажи подменялась ценой покупки и доход
    всегда был 0 (проверено: 10–15.12 реально +563 ₽, в журнале 0).
    """
    ex = a.last_execution("TMON", op, minutes, figi=FIGI_TMON)
    return float(ex["avg_price"]) if ex and ex.get("avg_price") else 0.0


def send_tg(text: str) -> bool:
    """Отчёт о входе — в ЛС владельца. Токен и chat_id берутся из env/secrets.local.json,
    в коде и в git их нет."""
    try:
        token = secret("TG_BOT_TOKEN")
        chat_id = secret("TG_CHAT_ID")
        if not token or not chat_id:
            print("⚠️ Казначей: TG_BOT_TOKEN/TG_CHAT_ID не заданы — отчёт не отправлен")
            return False
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        data = urllib.parse.urlencode({"chat_id": chat_id, "text": text,
                                       "disable_web_page_preview": "1"}).encode()
        with urllib.request.urlopen(urllib.request.Request(url, data=data), timeout=20) as r:
            return bool(json.load(r).get("ok"))
    except Exception as e:
        print(f"⚠️ TG-отправка не удалась: {e}")
        return False


def buy(a):
    st = load_state()
    pos = tmon_pos(a)
    # v1.12 (09.12): источник истины — БРОКЕР, не state. Инцидент 09.12: владелец
    # вручную продал TMON утром, state.held остался True → buy пропускал покупку
    # («уже в позиции (0 паёв)») хотя паёв не было. Синхронизируем state по факту.
    if st.get("held") and pos <= 0:
        st["held"] = False; st["lots"] = 0; st["buy_price"] = 0.0
        st["buy_sum"] = 0.0; st["bought_at"] = None; st["bought_tag"] = ""
        save_state(st)
        print("Казначей: state был held=True, но паёв нет (ручная продажа) — state синхронизирован")
    if pos > 0:
        print(f"Казначей: уже в позиции ({pos:g} паёв) — покупку пропускаю")
        return 0
    free = rub_money(a)
    ask = ask_price(a)
    if ask <= 0:
        print("⛔ Казначей: нет ask TMON (стакан пуст/рынок закрыт) — покупку пропускаю")
        journal({"action": "buy_skip", "reason": "no_ask", "free": free})
        return 0
    # v1.13: защита от битого/устаревшего стакана — иначе qty = avail // 0.01 даст
    # заявку на миллионы паёв. Разрешаем ask в коридоре ±10% от последней цены.
    last = last_price(a)
    if last > 0 and (ask < last * 0.9 or ask > last * 1.1):
        print(f"⛔ Казначей: ask {ask:.4f} вне коридора от last {last:.4f} — покупку пропускаю")
        journal({"action": "buy_skip", "reason": "bad_ask", "ask": ask, "last": last})
        return 0
    # v1.11: free − заблокированные − маржа − ГО фьючерсов − 1% (решение владельца
    # 04.12 «как в приложении»; верифицировано 5/5 на отказах 03–04.12: заявка проходит,
    # если остаток ≥ маржа_до + |ГО|; сама покупка TMON добавляет 5% маржи уже после сделки).
    mg = margin_start(a)
    blk = blocked_rub(a)
    go = go_futures(a)
    avail = free - blk - mg - go - free * 0.01
    qty = int(avail // ask) if avail > 0 else 0
    if qty < 1:
        print(f"⛔ Казначей: пропуск покупки — свободных {free:,.0f} ₽, заблокировано {blk:,.0f} ₽, "
              f"маржа {mg:,.0f} ₽, ГО {go:,.0f} ₽, ask {ask:,.2f} ₽ (доступно {avail:,.0f} ₽)")
        return 0
    # Одна заявка на весь доступный объём (формула владельца: свободные − блокировки − маржа − ГО − 1%).
    # Если брокер всё же отклонит (30049) — фиксируем и сообщаем, повторных попыток не делаем.
    r = safe_order(a, qty, "Buy")
    if not r:
        journal({"action": "buy_fail", "lots": qty, "free": free, "margin": mg, "ask": ask,
                 "blocked": blk, "go": go})
        print(f"⛔ Казначей: заявка Buy {qty:g} TMON не исполнилась")
        return 0
    # v1.13: факт исполнения — из позиции брокера, а не из предположения.
    # Market-заявка может исполниться частично; раньше state писал qty вслепую.
    done = 0
    for _ in range(6):
        done = int(tmon_pos(a))
        if done >= qty:
            break
        time.sleep(1.5)
    if done <= 0:
        journal({"action": "buy_nofill", "lots": qty, "free": free, "ask": ask})
        print(f"⛔ Казначей: заявка Buy {qty:g} TMON не исполнилась (позиция 0)")
        return 0
    if done < qty:
        print(f"⚠️ Казначей: частичное исполнение — {done:g} из {qty:g} паёв")
    fact = fact_price(a, "Buy", 10) or ask
    st.update({
        "held": True, "lots": done, "buy_price": fact,
        "buy_sum": round(fact * done, 2), "bought_at": now_iso(), "bought_tag": "evening",
    })
    save_state(st)
    journal({"action": "buy", "lots": done, "price": fact, "sum": st["buy_sum"],
             "free": free})
    # Отчёт о входе — в ЛС владельца, stdout молчит (крон-доставка не дублирует).
    send_tg(f"🛒 Казначей: вход — {done:g} паёв TMON @ {fact:.4f} ≈ {st['buy_sum']:,.2f} ₽ | "
            f"(свободные до входа {free:,.0f} ₽)")
    return 0


def sell(a, tag: str = "morning"):
    st = load_state()
    pos = tmon_pos(a)
    # v1.12 (09.12): при факте pos=0 синхронизировать state (владелец мог продать
    # вручную; раньше sell_fail продавал по state.lots=3243 несуществующих паёв).
    if pos <= 0:
        if st.get("held"):
            st["held"] = False; st["lots"] = 0; st["buy_price"] = 0.0
            st["buy_sum"] = 0.0; st["bought_at"] = None; st["bought_tag"] = ""
            save_state(st)
        return 0  # нечего продавать — молчим
    # Выходные: позицию держим (доход копится за каждый день владения, вкл. выходные).
    # Покупка в ПТ 21:00 => СБ+ВС+ночь на ПН = 3 ночи дохода.
    wd = datetime.now(timezone.utc).astimezone().weekday()
    if wd >= 5:
        print(f"Казначей[{tag}]: выходные — паи держим ({pos:g}), доход копится; продам в ПН 09:15")
        return 0
    lots = int(pos) if pos > 0 else int(st.get("lots") or 0)
    if lots <= 0:
        return 0
    r = safe_order(a, lots, "Sell")
    if not r:
        journal({"action": "sell_fail", "lots": lots, "tag": tag})
        return 0
    # v1.13: проверяем фактическое исполнение (возможен частичный филл).
    remaining = lots
    for _ in range(6):
        remaining = int(tmon_pos(a))
        if remaining == 0:
            break
        time.sleep(1.5)
    sold = lots - remaining
    if sold <= 0:
        journal({"action": "sell_nofill", "lots": lots, "tag": tag})
        print(f"⛔ Казначей[{tag}]: заявка Sell {lots:g} TMON не исполнилась")
        return 0
    if remaining:
        print(f"⚠️ Казначей[{tag}]: частичное исполнение — продано {sold:g}, осталось {remaining:g}")
    price = fact_price(a, "Sell") or st.get("buy_price", 0.0)
    sell_sum = price * sold
    buy_price = st.get("buy_price") or 0.0
    delta = (price - buy_price) / buy_price * 100.0 if buy_price else 0.0
    profit = (price - buy_price) * sold if buy_price else 0.0
    if remaining:
        st.update({"held": True, "lots": remaining,
                   "buy_sum": round(buy_price * remaining, 2)})
    else:
        st.update({"held": False, "lots": 0, "buy_price": 0.0, "buy_sum": 0.0,
                   "bought_at": None, "bought_tag": ""})
    save_state(st)
    journal({"action": "sell", "lots": sold, "remaining": remaining, "price": price,
             "sum": sell_sum, "profit": round(profit, 2), "pct": round(delta, 4), "tag": tag})
    who = "🛡" if tag == "safety" else "💸"
    print(f"{who} Казначей[{tag}]: продано {sold:g} паёв TMON @ {price:.4f} = {sell_sum:,.2f} ₽ | "
          f"доход {profit:+,.2f} ₽ ({delta:+.2f}%)")
    return 0


def status(a):
    free = rub_money(a)
    mg = margin_start(a)
    pos = tmon_pos(a)
    blk = blocked_rub(a)
    go = go_futures(a)
    print(f"[status] рубли={free:,.2f} | TMON-паёв={pos:g} | заблокировано={blk:,.2f} | "
          f"старт.маржа={mg:,.2f} | ГО={go:,.2f} | "
          f"на вход (free−blk−маржа−ГО−1%)={free-blk-mg-go-free*0.01:,.2f} ₽")


def plan(a):
    """Расчёт без заявки: qty = (свободные − заблокированные − маржа − ГО − 1%) ÷ ask."""
    free = rub_money(a)
    mg = margin_start(a)
    blk = blocked_rub(a)
    go = go_futures(a)
    ask = ask_price(a)
    avail = free - blk - mg - go - free * 0.01
    qty = int(avail // ask) if ask > 0 and avail > 0 else 0
    print(f"[plan] свободные={free:,.2f} | заблокировано={blk:,.2f} | маржа={mg:,.2f} | "
          f"ГО={go:,.2f} | 1%={free*0.01:,.2f} | ask={ask:.4f} | "
          f"купили бы {qty:g} паёв ≈ {qty*ask:,.2f} ₽ (на покупку {avail:,.2f} ₽)")


def main():
    action = sys.argv[1] if len(sys.argv) > 1 else "status"
    a = api()
    if action == "buy":
        return buy(a)
    elif action == "sell":
        return sell(a, "morning")
    elif action == "safety":
        return sell(a, "safety")
    elif action == "plan":
        return plan(a)
    elif action == "status":
        status(a)
        return 0
    print(f"⛔ Казначей: неизвестный режим '{action}' (buy|sell|safety|status|plan)")
    return 2


if __name__ == "__main__":
    sys.exit(main())
