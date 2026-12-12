"""Крон Казначея: 11:20 — страховочная продажа (если 09:15 не исполнилась). Молчит, если продано."""
import os, runpy, sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.argv = ["treasury_bot.py", "safety"]
runpy.run_path(os.path.join(BASE, "v1", "treasury_bot.py"), run_name="__main__")
