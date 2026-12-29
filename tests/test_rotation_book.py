"""轮动账本：``realized``（按年已实现盈亏）的读写与 ``settle`` 累计。"""

from __future__ import annotations

import config
import rotation as rot
from tests.helpers import make_panel

BP = config.BACKTEST


def test_book_realized_roundtrip_and_old_book_compatible():
    """``book_to_dict`` / ``book_from_dict`` 保留 realized / realized_base；旧账本（没有字段）读出为空字典。"""
    book = rot.Book(cash=1000.0, realized={2026: -123.45, 2025: 200.0}, realized_base={2026: 100000.0})
    payload = rot.book_to_dict(book)
    assert payload["realized"] == {"2025": 200.0, "2026": -123.45}
    assert payload["realized_base"] == {"2026": 100000.0}
    restored = rot.book_from_dict(payload)
    assert restored.realized == {2025: 200.0, 2026: -123.45}
    assert restored.realized_base == {2026: 100000.0}

    old = {
        "version": 1, "cash": 100.0, "positions": [], "cooldown": {}, "pending": None,
        "settled_through": 0, "updated": 0,
    }
    assert rot.book_from_dict(old).realized == {} and rot.book_from_dict(old).realized_base == {}


def test_settle_accumulates_realized_pnl_by_year():
    """卖出成交按成交日的年份累计 ``realized``（买入不影响；卖出费用已扣在 ``Fill.pnl`` 里）。"""
    close = [[10.0], [10.0]]
    panel = make_panel(close, codes=[600000], dates=[20261229, 20261230])
    pos = rot.Position(600000, 1000, 20261229, 10.0, 1.0)
    book = rot.Book(cash=10000.0, positions=(pos,), realized={2025: 500.0, 2026: 10.0})
    order = rot.SellOrder(600000, 1000, 9.50, "测试")
    orders = rot.Orders(signal_date=20261229, for_date=20261230, sells=(order,))
    new_book, fills = rot.settle(book, orders, panel, 1, col={600000: 0})
    assert len(fills) == 1 and fills[0].filled
    assert new_book.realized[2026] == 10.0 + fills[0].pnl
    assert new_book.realized[2025] == 500.0  # 其它年份不变
    assert fills[0].pnl < 0  # 平价卖出，扣掉双边费用后为负


def test_settle_buy_does_not_touch_realized():
    """买入成交只动现金与持仓，不改 ``realized``。"""
    close = [[10.0], [10.0]]
    panel = make_panel(close, codes=[600000], dates=[20261229, 20261230])
    book = rot.Book(cash=10000.0, realized={2026: 10.0})
    order = rot.BuyOrder(600000, 1000, 10.20, 1.0)
    orders = rot.Orders(signal_date=20261229, for_date=20261230, buys=(order,))
    new_book, fills = rot.settle(book, orders, panel, 1, col={600000: 0})
    assert len(fills) == 1 and fills[0].filled
    assert new_book.realized == {2026: 10.0}
