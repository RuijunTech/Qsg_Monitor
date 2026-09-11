"""题材指数计算引擎（等权昨收归一，dirty-flag 驱动）。

设计要点
--------
* 等权重：各成分股的 ratio = price / pre_close，全题材均值即为指数值（base=1.000）。
* 集合竞价（session="auction"）：price=0 时用 bid_p1 代替。
* dirty-flag：tick() 标记题材脏；compute_all() 只重算脏题材并清标志。
* 非活跃题材（active=False）：tick() 不标记，compute_all() 不计算。
* 昨收 ≤ 0 的成分股：跳过，不计入 active_n。

Usage::

    engine = IndexEngine(topic_window=tw, rt_cache=rc)
    # on each quote tick:
    engine.tick("000001.SZ")
    # on each 1-second aggregation boundary:
    updates = engine.compute_all()   # {ts_code: {value, pct_chg, active_n, name}}
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .topic_window import TopicWindow
    from .realtime import RealtimeCache


# ── helpers ───────────────────────────────────────────────────────────────────


def _effective_price(price: float, bid_p1: float) -> float:
    """Return bid_p1 when price=0 (auction fallback)."""
    return price if price > 0.0 else bid_p1


def _build_stock_to_topics(topics: dict[str, dict]) -> dict[str, set[str]]:
    """Build inverted index: con_code → {ts_code, ...}."""
    inv: dict[str, set[str]] = defaultdict(set)
    for ts, meta in topics.items():
        for con in meta["members"]:
            inv[con].add(ts)
    return dict(inv)


def _compute_topic_index(ts: str, meta: dict, rt_cache: "RealtimeCache") -> dict | None:
    """Compute equal-weight index for one active topic.

    Returns None when no valid member data is available.
    """
    ratios: list[float] = []
    for con in meta["members"]:
        rt = rt_cache.get(con)
        if rt is None or rt.pre_close <= 0.0:
            continue
        price = _effective_price(rt.price, rt.bid_p1)
        if price > 0.0:
            ratios.append(price / rt.pre_close)

    if not ratios:
        return None

    value = sum(ratios) / len(ratios)
    return {
        "value":    round(value, 6),
        "pct_chg":  round((value - 1.0) * 100.0, 4),
        "active_n": len(ratios),
        "name":     meta["name"],
    }


# ── IndexEngine ───────────────────────────────────────────────────────────────


@dataclass
class IndexEngine:
    """Equal-weight sector index engine with dirty-flag incremental updates.

    Args:
        topic_window: provides ``.topics`` mapping ts_code → meta dict.
        rt_cache: provides ``.get(con_code)`` → StockRealtime | None.
    """

    topic_window: "TopicWindow"
    rt_cache:     "RealtimeCache"

    _dirty_topics:   set[str]        = field(default_factory=set,  init=False)
    _index_values:   dict[str, dict] = field(default_factory=dict, init=False)
    _stock_to_topics: dict[str, set[str]] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        self._stock_to_topics = _build_stock_to_topics(self.topic_window.topics)

    # ── public API ────────────────────────────────────────────────────────────

    def tick(self, con_code: str) -> None:
        """Notify engine that *con_code* has a new tick.

        Marks every active topic that contains this stock as dirty.
        Unknown stocks are silently ignored.
        """
        for ts in self._stock_to_topics.get(con_code, set()):
            meta = self.topic_window.topics.get(ts, {})
            if meta.get("active"):
                self._dirty_topics.add(ts)

    def compute_all(self) -> dict[str, dict]:
        """Recompute all dirty topics and return updated index snapshots.

        Clears the dirty set after processing.

        Returns:
            Mapping of ts_code → {value, pct_chg, active_n, name} for every
            topic that was dirty and has at least one valid member.
        """
        updated: dict[str, dict] = {}
        for ts in list(self._dirty_topics):
            meta = self.topic_window.topics.get(ts)
            if not meta or not meta.get("active"):
                continue
            entry = _compute_topic_index(ts, meta, self.rt_cache)
            if entry is not None:
                self._index_values[ts] = entry
                updated[ts] = entry
        self._dirty_topics.clear()
        return updated

    def get_index(self, ts_code: str) -> dict | None:
        """Return the last computed index snapshot for *ts_code*, or None."""
        return self._index_values.get(ts_code)

    def all_indices(self) -> dict[str, dict]:
        """Return a copy of all cached index snapshots."""
        return dict(self._index_values)
