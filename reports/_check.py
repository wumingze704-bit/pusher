import ast
import pathlib

s = pathlib.Path("tests/test_reconcile.py").read_text(encoding="utf-8")
print("use_filtered", s.count("use_filtered(monkeypatch"), "use_bs", s.count("use_bs("))
ast.parse(s)
print("syntax ok")
