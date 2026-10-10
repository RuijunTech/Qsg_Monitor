"""因子信号最新值内存表（Qsg_Monitor 侧）。

链路：hlib 因子信号（`.so`）由 `qsg-signal-live` 在**间隔 flush** 时写入共享内存序列
（`/dev/shm/qsg_factors`，SeqSegment 布局）→ `ShmSignalReader` 按游标增量读 →
本模块按 ``(name, symbol)`` 保存**最新一条** SignalData，供 API / 策略计算任务
按间隔访问，无需自己重放游标。

信号清单（见 qsg-aggregation `docs/plan_realtime_factor_shm.md`）：

- `score1006/`：limit_up_time、limit_up_amount、limit_up_cancel、
  limit_up_strength、limit_up_jump、limit_up_momentum
- `score/`：auction_metrics_0920、tw_active_order_flow_decay10m

每条 SignalData 形如::

    {"name": "limit_up_strength", "symbol": "600000.SH", "ts": 1.7e18,
     "ts_event": 1.7e18, "signal_type": "TimeSeries",
     "values": [["value", 0.42], ["order_imbalance", 0.42], ...]}

`values` 是 ``[[字段名, 数值], ...]``，可用 :func:`get_value` 取单字段。
"""

from __future__ import annotations

import threading
from typing import Any

# 因子链路承载的信号名（与 qsg-signal-live 加载的 8 个 .so 对应）
FACTOR_SIGNALS = frozenset(
    {
        "limit_up_time",
        "limit_up_amount",
        "limit_up_cancel",
        "limit_up_strength",
        "limit_up_jump",
        "limit_up_momentum",
        "auction_metrics_0920",
        "tw_active_order_flow_decay10m",
    }
)

_lock = threading.Lock()
# (signal_name, symbol) → 最新 SignalData dict
_latest: dict[tuple[str, str], dict[str, Any]] = {}
_generation = 0


def update_factors(signals: list[dict[str, Any]]) -> int:
    """用一批新读出的 SignalData 更新最新值表，返回更新条数。

    同 ``(name, symbol)`` 后到覆盖先到（这 8 个信号都是 1 次/天/symbol，
    覆盖语义天然幂等；宿主重启重放时也靠它去重）。
    """
    global _generation

    n = 0
    with _lock:
        for sig in signals:
            name = sig.get("name", "")
            symbol = sig.get("symbol", "")
            if not name or not symbol:
                continue
            _latest[(name, symbol)] = sig
            n += 1
        if n:
            _generation += 1
    return n


def get_factor(name: str, symbol: str) -> dict[str, Any] | None:
    """取单个 ``(signal, symbol)`` 的最新 SignalData；无则 None。"""
    with _lock:
        return _latest.get((name, symbol))


def get_value(name: str, symbol: str, field: str) -> float | None:
    """取单个 ``(signal, symbol)`` 某字段的最新值；无则 None。

    ``field`` 是 ``values`` 里的字段名（如 ``"value"`` / ``"order_imbalance"``）。
    """
    sig = get_factor(name, symbol)
    if not sig:
        return None
    for k, v in sig.get("values", []):
        if k == field:
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
    return None


def factors_for(
    name: str | None = None, symbol: str | None = None
) -> list[dict[str, Any]]:
    """按信号名/代码过滤当前全部最新因子值（两者皆 None = 全量）。"""
    with _lock:
        items = list(_latest.items())
    out: list[dict[str, Any]] = []
    for (n, s), sig in items:
        if name is not None and n != name:
            continue
        if symbol is not None and s != symbol:
            continue
        out.append(sig)
    return out


def factors_snapshot() -> tuple[list[dict[str, Any]], int]:
    """Atomically return all latest frames and their store generation."""
    with _lock:
        return list(_latest.values()), _generation


def clear() -> None:
    """清空（交易日切换 / 测试用）。"""
    global _generation

    with _lock:
        _latest.clear()
        _generation += 1
