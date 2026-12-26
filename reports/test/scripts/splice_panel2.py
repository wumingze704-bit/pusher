"""把 new_panel_block.txt 替换 data_manager.py 中 _stream_history … load_panel 这一整段（一次性工具）。"""
import ast
from pathlib import Path

root = Path(__file__).resolve().parents[3]
src = root / "data_manager.py"
lines = src.read_text(encoding="utf-8").splitlines(keepends=True)
tree = ast.parse("".join(lines))
funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
start = funcs["_stream_history"].lineno - 1          # 0-based
end = funcs["load_panel"].end_lineno               # exclusive
block = (root / "reports/test/scripts/new_panel_block.txt").read_text(encoding="utf-8")
new_lines = lines[:start] + [block.rstrip("\n") + "\n"] + lines[end:]
out = "".join(new_lines)
ast.parse(out)
src.write_text(out, encoding="utf-8")
print("replaced lines", start + 1, end, "with", block.count("\n"), "lines")
