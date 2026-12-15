#!/usr/bin/env python3
"""
Модуль API Т-Инвестиций v3 — новый T-Invest REST API (developer.tbank.ru / invest-public-api).

Новый API (2026): https://invest-public-api.tinkoff.ru/rest/<Service>/<Method>
Работает и для боевого, и для песочницы (SandboxService).
Поддержка российских сертификатов Минцифры через certs/ru_ca_bundle.pem.

Режимы:
    sandbox=True  — SandboxService: открытие счёта, пополнение, заявки на песочный счёт
    sandbox=False — боевые заявки (только для чтения портфеля/свечей по умолчанию)
"""

import json, os, time
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict

import requests

# ─────────────────────────────────────────
# Константы
# ─────────────────────────────────────────
API_BASE = "https://invest-public-api.tinkoff.ru/rest"
CA_BUNDLE = os.path.join(os.path.dirname(__file__), "certs", "ru_ca_bundle.pem")
FIGI_CACHE_FILE = os.path.join(os.path.dirname(__file__), "out", "figi_cache.json")

SERVICE_MARKET = "tinkoff.public.invest.api.contract.v1.MarketDataService"
SERVICE_ORDERS = "tinkoff.public.invest.api.contract.v1.OrdersService"
SERVICE_OPER = "tinkoff.public.invest.api.contract.v1.OperationsService"
SERVICE_SANDBOX = "tinkoff.public.invest.api.contract.v1.SandboxService"
SERVICE_INSTR = "tinkoff.public.invest.api.contract.v1.InstrumentsService"
SERVICE_USERS = "tinkoff.public.invest.api.contract.v1.UsersService"
SERVICE_STOP = "tinkoff.public.invest.api.contract.v1.StopOrdersService"

# Интервалы нового API
CANDLE_INTERVAL_MAP = {
    "1min": 1, "5min": 2, "15min": 3, "60min": 6, "240min": 7, "day": 9,
}
DIRECTION_BUY = "ORDER_DIRECTION_BUY"
DIRECTION_SELL = "ORDER_DIRECTION_SELL"
ORDER_MARKET = "ORDER_TYPE_MARKET"
ORDER_LIMIT = "ORDER_TYPE_LIMIT"


class ApiError(Exception):
    def __init__(self, message: str, code: int = None, description: str = None):
        super().__init__(message)
        self.code = code
        self.description = description


def _ts(dt: datetime) -> str:
    """datetime → ISO 8601 с часовым поясом (для API)."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _money(value) -> float:
    """{'units': 123, 'nano': 456000000} → 123.456"""
    if isinstance(value, (int, float)):
        return float(value)
    if not value:
        return 0.0
    units = int(value.get("units", 0) or 0)
    nano = int(value.get("nano", 0) or 0)
    sign = -1 if (units < 0 or nano < 0) else 1
    return units + sign * abs(nano) / 1e9


class TInvestAPI:
    """Клиент нового T-Invest REST API (песочница/боевой)."""

    def __init__(self, token: str = None, sandbox: bool = True):
        self.token = token or os.environ.get("TINVEST_TOKEN", "")
        self.sandbox = sandbox
        self.account_id: Optional[str] = None
        self._figi_cache = self._load_figi_cache()
        self._positions_cache = None
        self._last_positions_fetch = 0
        self._candles_cache = {}          # v6.16.4: кэш свечей (бумажные боты на API)
        self._candles_cache_ts = {}
        self._candles_ttl = 20.0          # сек — 8 ботов × тик 10-15с иначе упрутся в лимиты

        if not self.token:
            raise ValueError("Токен API не указан")

    # ─── helpers ───
    def _load_figi_cache(self) -> dict:
        if os.path.exists(FIGI_CACHE_FILE):
            try:
                with open(FIGI_CACHE_FILE, "r") as f:
                    return json.load(f)
            except Exception:
                pass
        return {}

    def _save_figi_cache(self):
        os.makedirs(os.path.dirname(FIGI_CACHE_FILE), exist_ok=True)
        with open(FIGI_CACHE_FILE, "w") as f:
            json.dump(self._figi_cache, f, indent=1)

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(self, service: str, method: str, body: dict = None,
                 retries: int = 3) -> dict:
        url = f"{API_BASE}/{service}/{method}"
        verify = CA_BUNDLE if os.path.exists(CA_BUNDLE) else True
        for attempt in range(retries):
            try:
                resp = requests.post(
                    url, headers=self._headers(), json=body or {},
                    timeout=30, verify=verify,
                )
                if resp.status_code == 429:
                    time.sleep(1.5)
                    continue
                if resp.status_code >= 400:
                    try:
                        err = resp.json()
                        desc = err.get("description", "")
                        code = err.get("code")
                        # 401 без описания — токен невалиден
                        if resp.status_code == 401:
                            raise ApiError(
                                "Неверный или неактивный токен API",
                                code=401, description=desc)
                    except Exception:
                        desc = resp.text[:300]
                        code = resp.status_code
                    raise ApiError(f"API {resp.status_code}: {desc}", code=code, description=desc)
                return resp.json()
            except requests.ConnectionError as e:
                if attempt == retries - 1:
                    raise ApiError(f"Сеть: {e}")
                time.sleep(1.0)
            except requests.Timeout:
                if attempt == retries - 1:
                    raise ApiError("Таймаут сети")
                time.sleep(1.0)
        raise ApiError("Не удалось выполнить запрос")

    # ─── Аккаунт (песочница) ───
    def ensure_account(self) -> Optional[str]:
        """Открыть sandbox-счёт, если нет. Возвращает account_id."""
        if self.account_id:
            return self.account_id
        if not self.sandbox:
            # Боевой режим: реальный ID счёта из UsersService/GetAccounts.
            # (раньше был хардкод "default" — боевые заявки не прошли бы)
            try:
                data = self._request(SERVICE_USERS, "GetAccounts", retries=2)
                accounts = [a for a in data.get("accounts", [])
                            if a.get("status") in (None, "ACCOUNT_STATUS_OPEN")]
                if accounts:
                    self.account_id = accounts[0].get("id")
                    print(f"[api] боевой счёт: {self.account_id} «{accounts[0].get('name', '')}»")
                    return self.account_id
            except ApiError as e:
                print(f"[api] GetAccounts: {e}")
            return None
        try:
            data = self._request(SERVICE_SANDBOX, "OpenSandboxAccount")
            acc = data.get("accountId")
            if acc:
                self.account_id = acc
                print(f"[sandbox] счёт открыт: {acc}")
                return acc
        except ApiError as e:
            print(f"[sandbox] OpenSandboxAccount: {e}")
        # fallback: список счетов
        try:
            data = self._request(SERVICE_SANDBOX, "GetSandboxAccounts")
            for a in data.get("accounts", []):
                return a.get("id")
        except ApiError:
            pass
        return None

    def topup(self, currency: str = "rub", amount: float = 300_000):
        """Пополнить песочный счёт виртуальной валютой."""
        if not self.sandbox:
            return
        acc = self.ensure_account()
        if not acc:
            return
        try:
            self._request(SERVICE_SANDBOX, "SandboxPayIn", {
                "accountId": acc,
                "amount": {"units": int(amount), "nano": 0, "currency": currency},
            })
            print(f"[sandbox] пополнено {amount:,.0f} {currency}")
        except ApiError as e:
            print(f"[sandbox] SandboxPayIn: {e}")

    # ─── Инструменты / FIGI ───
    def get_figi(self, ticker: str) -> Optional[str]:
        if ticker in self._figi_cache:
            return self._figi_cache[ticker]
        try:
            data = self._request(SERVICE_INSTR, "FindInstrument", {
                "query": ticker, "instrumentKind": "INSTRUMENT_TYPE_FUTURES",
            })
            items = data.get("instruments", [])
            if items:
                # ищем точное совпадение по тикеру
                best = next((x for x in items if x.get("ticker") == ticker), items[0])
                figi = best.get("figi")
                if figi:
                    self._figi_cache[ticker] = figi
                    self._save_figi_cache()
                    return figi
        except ApiError as e:
            print(f"[figi] {ticker}: {e}")
        except Exception as e:
            print(f"[figi] {ticker}: {e}")
        return None

    # ─── Свечи ───
    def get_candles(self, ticker: str, interval: str = "1min",
                    from_date=None, to_date=None,
                    limit: int = 2000) -> List[Dict]:
        """Свечи через MarketDataService.GetCandles (по figi)."""
        figi = self.get_figi(ticker)
        if not figi:
            return []

        key = (ticker.upper(), interval)
        now = time.time()
        cached = self._candles_cache.get(key)
        if cached is not None and now - self._candles_cache_ts.get(key, 0) < self._candles_ttl:
            return cached

        api_interval = CANDLE_INTERVAL_MAP.get(interval, 1)
        if to_date is None:
            to_date = datetime.utcnow()
        if from_date is None:
            from_date = to_date - timedelta(hours=24)

        all_candles = []
        chunk_start = from_date
        while chunk_start < to_date:
            chunk_end = min(chunk_start + timedelta(hours=24), to_date)
            try:
                data = self._request(SERVICE_MARKET, "GetCandles", {
                    "figi": figi,
                    "interval": api_interval,
                    "from": _ts(chunk_start),
                    "to": _ts(chunk_end),
                })
                for c in data.get("candles", []):
                    all_candles.append({
                        "time": c.get("time"),
                        "o": _money(c.get("open")),
                        "h": _money(c.get("high")),
                        "l": _money(c.get("low")),
                        "c": _money(c.get("close")),
                        "v": int(c.get("volume", 0)),
                    })
            except ApiError as e:
                print(f"[candles] {ticker}: {e}")
                break
            chunk_start = chunk_end
            time.sleep(0.3)

        seen = set()
        result = []
        for c in sorted(all_candles, key=lambda x: x["time"]):
            if c["time"] not in seen:
                seen.add(c["time"])
                result.append(c)
        result = result[-limit:]
        if result:
            self._candles_cache[key] = result
            self._candles_cache_ts[key] = time.time()
        return result

    # ─── Позиции / портфель ───
    def get_positions(self, force: bool = False) -> List[Dict]:
        """
        Позиции: [{ticker, figi, lots, direction, avg_price,
                   current_price, pnl_rub}, ...]
        Песочница: GetSandboxPositions; боевой: OperationsService.GetPositions.
        """
        if not force and self._positions_cache and time.time() - self._last_positions_fetch < 5:
            return self._positions_cache
        acc = self.ensure_account()
        if not acc:
            return []
        try:
            if self.sandbox:
                data = self._request(SERVICE_SANDBOX, "GetSandboxPositions", {"accountId": acc})
            else:
                data = self._request(SERVICE_OPER, "GetPositions", {"accountId": acc})
            positions = []

            def _parse_num(v):
                """units/nano могут быть числами ИЛИ строками (новый API)."""
                if isinstance(v, dict):
                    try:
                        return float(str(v.get("units", 0)) or 0) + float(str(v.get("nano", 0)) or 0) / 1e9
                    except (TypeError, ValueError):
                        return 0.0
                try:
                    return float(v)
                except (TypeError, ValueError):
                    return 0.0

            def _dir(balance):
                return "SHORT" if balance < 0 else "LONG"

            def _push(pos, bal, ticker_field):
                if abs(bal) < 0.5:
                    return
                figi = pos.get("figi") or ""
                ticker = pos.get(ticker_field, "") or self._figi_cache_reverse(figi) or figi
                avg = _parse_num(pos.get("averagePositionPricePt", pos.get("averagePositionPrice", {})))
                cur = _parse_num(pos.get("currentPrice", {}))
                positions.append({
                    "ticker": ticker,
                    "figi": figi,
                    "lots": int(round(abs(bal))),
                    "balance": bal,
                    "direction": _dir(bal),
                    "avg_price": avg,
                    "current_price": cur,
                    "pnl_rub": 0.0,
                })

            for pos in data.get("securities", []):
                _push(pos, _parse_num(pos.get("balance")), "ticker")
            for pos in data.get("futures", []):
                _push(pos, _parse_num(pos.get("balance")), "ticker")
            self._positions_cache = positions
            self._last_positions_fetch = time.time()
            return positions
        except ApiError as e:
            print(f"[positions] {e}")
            return []

    def _figi_cache_reverse(self, figi: str) -> Optional[str]:
        for t, f in self._figi_cache.items():
            if f == figi:
                return t
        return None

    def get_position(self, ticker: str) -> Optional[Dict]:
        for p in self.get_positions(force=True):
            if p["ticker"] == ticker.upper():
                return p
        return None

    def get_price(self, ticker: str) -> Optional[float]:
        candles = self.get_candles(ticker, "1min", limit=2)
        if candles:
            return candles[-1]["c"]
        return None

    # ─── Заявки ───
    def post_order(self, figi: str, lots: int, operation: str,
                   order_type: str = "Market", price: float = None) -> Dict:
        """
        Заявка. Песочница: PostSandboxOrder; боевой: OrdersService.PostOrder.
          operation:  "Buy" / "Sell"
          order_type: "Market" / "Limit"
        """
        acc = self.ensure_account()
        if not acc:
            raise ApiError("Нет счёта")
        body = {
            "accountId": acc,
            "instrumentId": figi,
            "quantity": int(lots),
            "orderType": ORDER_MARKET if order_type.upper() == "MARKET" else ORDER_LIMIT,
            "direction": DIRECTION_BUY if operation == "Buy" else DIRECTION_SELL,
        }
        if order_type == "Limit" and price:
            body["price"] = {"units": int(price), "nano": int(round((price % 1) * 1e9)),
                             "currency": "rub"}
        service = SERVICE_SANDBOX if self.sandbox else SERVICE_ORDERS
        method = "PostSandboxOrder" if self.sandbox else "PostOrder"
        resp = self._request(service, method, body)
        return {
            "order_id": resp.get("orderId"),
            "status": "executed" if resp.get("executedOrderId") else "placed",
            "executed_lots": resp.get("executedLots", lots),
            "operation": operation,
            "figi": figi,
        }

    def market_order(self, ticker: str, lots: int, operation: str) -> Dict:
        figi = self.get_figi(ticker)
        if not figi:
            raise ApiError(f"FIGI для {ticker} не найден")
        return self.post_order(figi, lots, operation, "Market")

    def limit_order(self, ticker: str, lots: int, operation: str, price: float) -> Dict:
        figi = self.get_figi(ticker)
        if not figi:
            raise ApiError(f"FIGI для {ticker} не найден")
        return self.post_order(figi, lots, operation, "Limit", price)

    def cancel_order(self, order_id: str) -> bool:
        acc = self.ensure_account()
        if not acc:
            return False
        try:
            service = SERVICE_SANDBOX if self.sandbox else SERVICE_ORDERS
            method = "CancelSandboxOrder" if self.sandbox else "CancelOrder"
            self._request(service, method, {"accountId": acc, "orderId": order_id})
            return True
        except ApiError:
            return False

    def get_orders(self) -> List[Dict]:
        acc = self.ensure_account()
        if not acc:
            return []
        try:
            service = SERVICE_SANDBOX if self.sandbox else SERVICE_ORDERS
            method = "GetSandboxOrders" if self.sandbox else "GetOrders"
            data = self._request(service, method, {"accountId": acc})
            return data.get("orders", [])
        except ApiError:
            return []

    # ─── Защитные стоп-заявки (TP/SL сразу после входа) ───
    def post_stop(self, ticker: str, lots: int, operation: str,
                  stop_price: float, limit_price: float = None,
                  stop_type: str = "STOP_LOSS") -> Dict:
        """
        Стоп-заявка на бирже (боевой и песочница).
          operation:  "Buy"/"Sell" — направление ЗАЯВКИ (встречное позиции)
          stop_type:  "STOP_LOSS" | "TAKE_PROFIT"
        Возвращает {order_id, placed}
        """
        figi = self.get_figi(ticker)
        if not figi:
            raise ApiError(f"FIGI для {ticker} не найден")
        acc = self.ensure_account()
        if not acc:
            raise ApiError("Нет счёта")
        if self.sandbox:
            body = {
                "accountId": acc,
                "instrumentId": figi,
                "quantity": int(lots),
                "stopPrice": {"units": int(stop_price), "nano": int(round((stop_price % 1) * 1e9)), "currency": "rub"},
                "direction": DIRECTION_BUY if operation == "Buy" else DIRECTION_SELL,
                "stopOrderType": "STOP_ORDER_TYPE_STOP_LOSS" if stop_type == "STOP_LOSS" else "STOP_ORDER_TYPE_TAKE_PROFIT",
                "expirationType": "STOP_EXPIRATION_TYPE_GOOD_TILL_CANCEL",
            }
            if stop_type == "TAKE_PROFIT" and limit_price:
                body["limitPrice"] = {"units": int(limit_price), "nano": int(round((limit_price % 1) * 1e9)), "currency": "rub"}
        else:
            # StopOrdersService (новый API): поле figi, enum'ы ТОЛЬКО числами,
            # expirationType=1 (GOOD_TILL_CANCEL). Проверено живыми пробами 18.08.2026.
            body = {
                "accountId": acc,
                "figi": figi,
                "quantity": int(lots),
                "stopPrice": {"units": int(stop_price), "nano": int(round((stop_price % 1) * 1e9))},
                "direction": 2 if operation == "Sell" else 1,
                "stopOrderType": 2 if stop_type == "STOP_LOSS" else 1,  # 1=TAKE_PROFIT, 2=STOP_LOSS
                "expirationType": 1,
            }
        service = SERVICE_SANDBOX if self.sandbox else SERVICE_STOP
        method = "PostSandboxStopOrder" if self.sandbox else "PostStopOrder"
        try:
            resp = self._request(service, method, body)
        except ApiError:
            # fallback: песочница может не поддерживать стоп — пробуем как обычная
            if self.sandbox:
                return {"order_id": None, "placed": False, "error": "stop_not_supported"}
            raise
        return {"order_id": resp.get("stopOrderId") or resp.get("orderId"),
                "placed": bool(resp.get("stopOrderId") or resp.get("orderId")),
                "status": resp.get("status", "placed")}

    def cancel_all_active(self, ticker: str = None) -> int:
        """Отмена всех активных стоп/лимитных заявок (по тикеру или всех)."""
        acc = self.ensure_account()
        if not acc:
            return 0
        cancelled = 0
        try:
            service = SERVICE_SANDBOX if self.sandbox else SERVICE_STOP
            method = "GetSandboxStopOrders" if self.sandbox else "GetStopOrders"
            data = self._request(service, method, {"accountId": acc})
            for o in data.get("stopOrders", []):
                figi = o.get("figi") or o.get("instrumentId") or ""
                if ticker and figi and figi != self.get_figi(ticker):
                    continue
                try:
                    cm = "CancelSandboxStopOrder" if self.sandbox else "CancelStopOrder"
                    self._request(service, cm, {"accountId": acc, "stopOrderId": o.get("stopOrderId")})
                    cancelled += 1
                except ApiError:
                    pass
        except ApiError:
            pass
        return cancelled

    # ─── Закрытие позиции ───
    def last_execution(self, ticker: str = None, operation: str = "Sell", minutes: int = 5,
                       figi: str = None) -> Dict:
        """v7: фактическая средняя цена исполнения из операций брокера.
        operation: 'Buy'/'Sell'; окно — последние N минут. None, если нет исполнений.

        v8 (15.12.2026): можно передать figi напрямую. get_figi ищет ТОЛЬКО фьючерсы
        (INSTRUMENT_TYPE_FUTURES), поэтому для фондов/акций (TMON и т.п.) он возвращал
        None → last_execution всегда None → «доход 0» в Казначее.
        """
        figi = figi or self.get_figi(ticker)
        acc = self.ensure_account()
        if not figi or not acc:
            return None
        from_utc = datetime.now(timezone.utc) - timedelta(minutes=max(1, minutes))
        data = self._request(SERVICE_OPER, "GetOperations", {
            "accountId": acc,
            "from": _ts(from_utc),
            "to": _ts(datetime.now(timezone.utc) + timedelta(minutes=1)),
            "state": "OPERATION_STATE_EXECUTED",
        })
        qty, s = 0, 0.0
        for o in data.get("operations", []):
            if o.get("figi") != figi:
                continue
            n = int(str(o.get("quantity") or 0))
            if n <= 0:
                continue
            pay = _money(o.get("payment", {}))
            if (operation == "Sell") != (pay > 0):
                continue
            s += _money(o.get("price", {})) * n
            qty += n
        if qty <= 0:
            return None
        return {"qty": qty, "avg_price": round(s / qty, 6)}

    def close_position(self, ticker: str, lots: int = None) -> Dict:
        pos = self.get_position(ticker)
        if not pos:
            return {"status": "no_position", "ticker": ticker}
        if lots is None:
            lots = pos["lots"]
        operation = "Sell" if pos["direction"] == "LONG" else "Buy"
        res = self.market_order(ticker, lots, operation)
        # v7: тянем фактическую цену исполнения (операция в отчёте появляется
        # с задержкой — до 3 попыток по 1с)
        for _ in range(3):
            try:
                rf = self.last_execution(ticker, operation, minutes=5)
            except Exception:
                rf = None
            if rf:
                res = dict(res)
                res["real_fill"] = rf
                break
            time.sleep(1.0)
        return res


# ─── Тест ───
if __name__ == "__main__":
    token = os.environ.get("TINVEST_TOKEN")
    if not token:
        print("Задайте токен в переменной окружения TINVEST_TOKEN. "
              "Не передавайте его аргументом: он попадёт в историю команд и список процессов.")
        raise SystemExit(1)
    api = TInvestAPI(token=token, sandbox=True)
    acc = api.ensure_account()
    print(f"Счёт: {acc}")
    figi = api.get_figi("USDRUBF")
    print(f"FIGI USDRUBF: {figi}")
    if figi:
        candles = api.get_candles("USDRUBF", "1min", limit=5)
        print(f"Свечей: {len(candles)}")
        if candles:
            print(f"Последняя: {candles[-1]}")
    pos = api.get_positions(force=True)
    print(f"Позиции: {pos}")