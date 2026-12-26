"""把 T07A/D4 的代码块拼进 data_manager.py（一次性工具）。"""
import ast
from pathlib import Path

root = Path(__file__).resolve().parents[3]
src = root / "data_manager.py"
text = src.read_text(encoding="utf-8")

if "import requests" not in text:
    text = text.replace("import pyarrow.parquet as pq\n", "import pyarrow.parquet as pq\nimport requests\n", 1)

lines = text.splitlines(keepends=True)
tree = ast.parse(text)
func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "fetch_snapshot_em")
block_a = (root / "reports/test/scripts/d4_block_a.txt").read_text(encoding="utf-8")
block_b = (root / "reports/test/scripts/d4_block_b.txt").read_text(encoding="utf-8")
new_lines = lines[: func.end_lineno] + [block_a, block_b] + lines[func.end_lineno:]
out = "".join(new_lines)
ast.parse(out)
src.write_text(out, encoding="utf-8")
print("inserted after line", func.end_lineno)
