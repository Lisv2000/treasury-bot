"""Крон Казначея: 09:15 — продажа TMON утром (деньги свободны к открытию сессии)."""
import os, runpy, sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.argv = ["treasury_bot.py", "sell"]
runpy.run_path(os.path.join(BASE, "v1", "treasury_bot.py"), run_name="__main__")
