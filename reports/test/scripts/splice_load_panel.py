"""把 reports/test/scripts/new_load_panel.txt 拼接到 data_manager.py 的 load_panel 位置（一次性工具）。"""
import ast
from pathlib import Path

root = Path(__file__).resolve().parents[3]
src = root / "data_manager.py"
lines = src.read_text(encoding="utf-8").splitlines(keepends=True)
tree = ast.parse("".join(lines))
func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "load_panel")
start, end = func.lineno - 1, func.end_lineno  # 0-based inclusive start, exclusive end
block = (root / "reports/test/scripts/new_load_panel.txt").read_text(encoding="utf-8")
new_lines = lines[:start] + [block.rstrip("\n") + "\n"] + lines[end:]
src.write_text("".join(new_lines), encoding="utf-8")
ast.parse("".join(new_lines))
print("spliced", start + 1, end)
