"""信号 → 快照更新：把共享内存读出的信号（封板事件/K线）写入 market 快照。

Rust 侧（SealSignal/KlineSignal）已产出信号，本模块负责把这些信号映射到
Python 侧的 market_state.tick_cache 快照（前端展示用）。
"""

import logging
from typing import Any

from ..market import state as market_state

logger = logging.getLogger(__name__)

# 封板事件码 → seal_state 标签
SEAL_EVENT_TYPE = {1.0: "first_seal", 2.0: "zhaban", 3.0: "reseal"}


def _ns_to_hms(ns: float) -> str:
    """纳秒时间戳 → 'HH:MM:SS'。"""
    if ns <= 0:
        return ""
    secs = int(ns / 1_000_000_000)
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _apply_seal_signal(sig: dict[str, Any]) -> None:
    """把封板事件信号应用到 StockSnapshot。"""
    symbol = sig.get("symbol", "")
    if not symbol:
        return
    vals = {k: v for k, v in sig.get("values", [])}
    event_code = vals.get("value", 0.0)
    first_seal_time = _ns_to_hms(vals.get("first_seal_time", 0.0))
    zhaban_count = int(vals.get("zhaban_count", 0.0))
    is_one_word = bool(vals.get("is_one_word", 0.0))

    snap = market_state.tick_cache.get_or_create(symbol)
    snap.is_one_word = snap.is_one_word or is_one_word
    if first_seal_time:
        snap.first_seal_time = first_seal_time
    snap.zhaban_count = zhaban_count

    if event_code == 1.0:  # 首封
        snap.is_sealed = True
        snap.seal_state = "首封"
        snap.is_touched = True
    elif event_code == 2.0:  # 炸板
        snap.is_sealed = False
        snap.seal_state = f"炸板×{zhaban_count}"
    elif event_code == 3.0:  # 回封
        snap.is_sealed = True
        snap.seal_state = f"回封(炸{zhaban_count}次)"


def apply_signals(signals: list[dict[str, Any]]) -> dict[str, int]:
    """把一批信号应用到快照，返回统计 {seal: n, kline: n}。"""
    stats = {"seal": 0, "kline": 0}
    for sig in signals:
        name = sig.get("name", "")
        if name == "seal":
            _apply_seal_signal(sig)
            stats["seal"] += 1
        elif name == "kline_1min":
            # K线信号暂不落到快照（前端图表后续接入），仅计数
            stats["kline"] += 1
    return stats
