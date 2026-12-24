"""pytest 公共配置：注册 live/perf 标记，并把项目根目录加入 sys.path。

``live`` 标记用于需要联网访问外部数据源（BaoStock / AKShare / 微信）的测试，
默认跳过（``pytest -m "not live"``）。
``perf`` 标记用于全市场规模的耗时/内存基准测试（3,400 × 1,250），默认跳过，
需要时用 ``pytest -m perf`` 单独运行。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def pytest_configure(config):
    """注册自定义标记，避免 PytestUnknownMarkWarning。"""
    config.addinivalue_line(
        "markers",
        "live: 需要联网访问外部数据源（BaoStock / AKShare / 微信）的测试，默认跳过",
    )
    config.addinivalue_line(
        "markers",
        "perf: 全市场规模（3,400 × 1,250）的耗时/内存基准测试，默认跳过（pytest -m perf）",
    )
