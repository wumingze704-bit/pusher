"""策略注册表（STRATEGIES §2.1）。

``REGISTRY`` 保存全部已注册的策略插件（默认参数），``get_strategy(name)`` 取一个策略，
``get_strategies(names)`` 取多个（按给定顺序）。

参数覆盖（§2.5）：``config.STRATEGY_PARAMS[name]`` 是允许的参数调整（只允许 §6.3 的
``key_params``，由 ``strategy-validate`` 记录版本）；也可以用 ``get_strategy(name, params=...)``
显式传入参数对象（回测 / 稳健性检验用 ``dataclasses.replace`` 生成副本）。
"""

from __future__ import annotations

import dataclasses
from typing import Any, Iterable

import config
from strategies import base
from strategies.base import ExitSpec, Reject, Setup, Strategy
from strategies import (
    box_breakout,
    breakout20,
    fb_relay,
    industry_momentum,
    low_turn_trend,
    momentum_pullback,
    oversold_bounce,
    panic_rebound,
    vcp,
    zt_pullback,
)

# 注册顺序（也是「同时启用多个策略」时的默认顺序参考）
STRATEGY_NAMES: tuple[str, ...] = (
    "vcp",
    "fb_relay",
    "zt_pullback",
    "momentum_pullback",
    "box_breakout",
    "panic_rebound",
    "breakout20",
    "oversold_bounce",
    "industry_momentum",
    "low_turn_trend",
)

_CLASSES: dict[str, type] = {
    "vcp": vcp.VcpStrategy,
    "fb_relay": fb_relay.FbRelayStrategy,
    "zt_pullback": zt_pullback.ZtPullbackStrategy,
    "momentum_pullback": momentum_pullback.MomentumPullbackStrategy,
    "box_breakout": box_breakout.BoxBreakoutStrategy,
    "panic_rebound": panic_rebound.PanicReboundStrategy,
    "breakout20": breakout20.Breakout20Strategy,
    "oversold_bounce": oversold_bounce.OversoldBounceStrategy,
    "industry_momentum": industry_momentum.IndustryMomentumStrategy,
    "low_turn_trend": low_turn_trend.LowTurnTrendStrategy,
}

_DEFAULT_PARAMS: dict[str, Any] = {
    "vcp": config.STRATEGY,
    "fb_relay": fb_relay.PARAMS,
    "zt_pullback": zt_pullback.PARAMS,
    "momentum_pullback": momentum_pullback.PARAMS,
    "box_breakout": box_breakout.PARAMS,
    "panic_rebound": panic_rebound.PARAMS,
    "breakout20": breakout20.PARAMS,
    "oversold_bounce": oversold_bounce.PARAMS,
    "industry_momentum": industry_momentum.PARAMS,
    "low_turn_trend": low_turn_trend.PARAMS,
}

REGISTRY: dict[str, Strategy] = {name: _CLASSES[name](_DEFAULT_PARAMS[name]) for name in STRATEGY_NAMES}


def default_params(name: str):
    """策略的默认参数对象（frozen dataclass）。"""
    _require_name(name)
    return _DEFAULT_PARAMS[name]


def default_param_dict(name: str) -> dict[str, Any]:
    """策略默认参数的可序列化字典（写成配置文件 / 报告用）。"""
    return dataclasses.asdict(default_params(name)) if dataclasses.is_dataclass(default_params(name)) else {}


def allowed_params(name: str) -> tuple[str, ...]:
    """该策略允许调整的参数名（§6.3：只有 ``key_params``）。"""
    return tuple(REGISTRY[name].key_params)


def strategy_params(name: str, overrides: dict[str, Any] | None = None):
    """按 ``config.STRATEGY_PARAMS[name]`` 与 ``overrides`` 生成参数对象（只允许 ``key_params``）。"""
    _require_name(name)
    base_params = _DEFAULT_PARAMS[name]
    merged: dict[str, Any] = {}
    for source in (config.STRATEGY_PARAMS.get(name) or {}, overrides or {}):
        for key, value in dict(source).items():
            if key not in REGISTRY[name].key_params:
                raise ValueError(f"{name} 不允许调整参数 {key}（只允许 {REGISTRY[name].key_params}）")
            merged[key] = value
    if not merged:
        return base_params
    return dataclasses.replace(base_params, **merged)


def get_strategy(name: str, params=None, overrides: dict[str, Any] | None = None) -> Strategy:
    """取一个策略插件；给出 ``params`` 或覆盖项时返回带该参数的副本。"""
    _require_name(name)
    if params is not None:
        return _CLASSES[name](params)
    if overrides or (config.STRATEGY_PARAMS.get(name) or {}):
        return _CLASSES[name](strategy_params(name, overrides))
    return REGISTRY[name]


def get_strategies(names: Iterable[str] | None = None) -> list[Strategy]:
    """取多个策略（默认 ``config.ACTIVE_STRATEGIES``），顺序即优先级。"""
    picked = list(config.ACTIVE_STRATEGIES if names is None else names)
    if not picked:
        raise ValueError("至少需要一个策略")
    return [get_strategy(str(name)) for name in picked]


def is_registered(name: str) -> bool:
    """策略名是否已注册。"""
    return str(name) in _CLASSES


def _require_name(name: str) -> None:
    if str(name) not in _CLASSES:
        raise KeyError(f"未注册的策略：{name}（已注册：{', '.join(STRATEGY_NAMES)}）")


__all__ = [
    "REGISTRY",
    "STRATEGY_NAMES",
    "ExitSpec",
    "Reject",
    "Setup",
    "Strategy",
    "allowed_params",
    "base",
    "default_param_dict",
    "default_params",
    "get_strategies",
    "get_strategy",
    "is_registered",
    "strategy_params",
]
