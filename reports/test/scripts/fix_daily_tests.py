"""把 test_daily_update.py 中的 ``dm.daily_update(TODAY)`` 改为显式 ``source="em"``（一次性工具）。"""
from pathlib import Path

root = Path(__file__).resolve().parents[3]
path = root / "tests/test_daily_update.py"
text = path.read_text(encoding="utf-8")
n_force = text.count('dm.daily_update(TODAY, force=True)')
n_plain = text.count("dm.daily_update(TODAY)")
text = text.replace('dm.daily_update(TODAY, force=True)', 'dm.daily_update(TODAY, source="em", force=True)')
text = text.replace("dm.daily_update(TODAY)", 'dm.daily_update(TODAY, source="em")')
path.write_text(text, encoding="utf-8")
print("replaced force:", n_force, "plain:", n_plain)
