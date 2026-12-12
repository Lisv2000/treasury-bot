"""Крон Казначея: 21:00 — покупка TMON на ночь."""
import os, runpy, sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.argv = ["treasury_bot.py", "buy"]
runpy.run_path(os.path.join(BASE, "v1", "treasury_bot.py"), run_name="__main__")
