"""SectorEngine：协调 tick 处理、指数计算、评分的主引擎。

Provides:
    SectorEngine
        .process(tick)      — per-tick: 更新实时缓存 + 标记脏题材
        .flush()            — 每秒调用: 重算脏题材指数+排名, 返回快照
        .get_stock(ts_code) — O(1): 合并静态+实时信息
        .all_indices()      — 返回所有已缓存指数快照（只读副本）
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..quote.codes import to_ts_code
from ..quote.models import QuoteTick
from .index_engine import IndexEngine
from .realtime import RealtimeCache
from .scoring import ScoringEngine

if TYPE_CHECKING:
    from .hist_cache import HistCache
    from .topic_window import TopicWindow


@dataclass
class SectorEngine:
    """题材监控主引擎，组合 TopicWindow / HistCache / RealtimeCache /
    IndexEngine / ScoringEngine。

    Args:
        topic_window:  TopicWindow 实例（题材成分数据）
        hist_cache:    HistCache 实例（盘前静态日频数据）
        float_mv_map:  {ts_code: 流通市值(万元)} 字典，供 RealtimeCache 用
    """

    topic_window: "TopicWindow"
    hist_cache:   "HistCache"
    float_mv_map: dict[str, float]

    _rt_cache:     RealtimeCache = field(init=False, repr=False)
    _idx_engine:   IndexEngine   = field(init=False, repr=False)
    _score_engine: ScoringEngine = field(init=False, repr=False)

    def __post_init__(self) -> None:
        self._rt_cache     = RealtimeCache(self.float_mv_map)
        self._idx_engine   = IndexEngine(self.topic_window, self._rt_cache)
        self._score_engine = ScoringEngine(self.hist_cache, self._rt_cache)

    # ── public API ────────────────────────────────────────────────────────────

    def process(self, tick: QuoteTick) -> None:
        """每 tick 调用：更新实时缓存，标记脏题材。"""
        self._rt_cache.update(tick)
        ts = to_ts_code(tick.code)
        self._idx_engine.tick(ts)

    def flush(self) -> dict:
        """每秒调用：重算脏题材指数和排名，返回快照。

        Returns:
            {
                "indices":  {ts_code: {value, pct_chg, active_n, name}},
                "rankings": {ts_code: [{ts_code, score, rank, detail}, ...]},
            }
        """
        indices  = self._idx_engine.compute_all()
        rankings = _build_rankings(indices, self.topic_window, self._score_engine)
        return {"indices": indices, "rankings": rankings}

    def get_stock(self, ts_code: str) -> dict:
        """合并静态 + 实时信息，O(1) 返回。

        始终返回 dict（hist/rt 缺失字段安全跳过）。
        """
        hist   = self.hist_cache.get(ts_code)
        rt     = self._rt_cache.get(ts_code)
        result = {"ts_code": ts_code}
        _merge_hist(result, hist)
        _merge_rt(result, rt)
        return result

    def all_rt(self) -> dict[str, "StockRealtime"]:
        """返回所有实时缓存（只读副本），供统一行情端点合并。"""
        return self._rt_cache.get_all()

    def all_indices(self) -> dict:
        """返回所有已缓存指数快照（只读副本）。"""
        return self._idx_engine.all_indices()


# ── private helpers ───────────────────────────────────────────────────────────


def _build_rankings(
    indices: dict[str, dict],
    topic_window: "TopicWindow",
    score_engine: ScoringEngine,
) -> dict[str, list[dict]]:
    """为每个有指数更新的题材计算龙头排名。"""
    rankings: dict[str, list[dict]] = {}
    for ts_code in indices:
        members = topic_window.get_members(ts_code)
        if members:
            rankings[ts_code] = score_engine.score_sector(ts_code, members)
    return rankings


def _merge_hist(result: dict, hist: object | None) -> None:
    """将 StockHist 字段写入 result；hist 为 None 时跳过。"""
    if hist is None:
        return
    result.update(
        {
            "float_mv":      getattr(hist, "float_mv",      0.0),
            "lu_days":       getattr(hist, "lu_days",        0),
            "limit_type":    getattr(hist, "limit_type",     ""),
            "pct_chg_1d":    getattr(hist, "pct_chg_1d",    0.0),
            "pct_chg_3d":    getattr(hist, "pct_chg_3d",    0.0),
            "pct_chg_5d":    getattr(hist, "pct_chg_5d",    0.0),
            "amount_avg_5d": getattr(hist, "amount_avg_5d", 0.0),
            "kpl_topics":    getattr(hist, "kpl_topics",    []),
            "recent_news":   getattr(hist, "recent_news",   []),
        }
    )


def _merge_rt(result: dict, rt: object | None) -> None:
    """将 StockRealtime 字段写入 result；rt 为 None 时跳过。"""
    if rt is None:
        return
    result.update(
        {
            "price":            getattr(rt, "price",            0.0),
            "pct_chg_today":    getattr(rt, "pct_chg_today",    0.0),
            "amount_today":     getattr(rt, "amount_today",     0.0),
            "bid_p1":           getattr(rt, "bid_p1",           0.0),
            "bid_v1":           getattr(rt, "bid_v1",           0),
            "ask_p1":           getattr(rt, "ask_p1",           0.0),
            "ask_v1":           getattr(rt, "ask_v1",           0),
            "seal_state":       getattr(rt, "seal_state",       "未触板"),
            "seal_amount":      getattr(rt, "seal_amount",      0.0),
            "first_touch_time": getattr(rt, "first_touch_time", ""),
            "first_seal_time":  getattr(rt, "first_seal_time",  ""),
            "session":          getattr(rt, "session",          "unknown"),
            "upper_limit":      getattr(rt, "upper_limit",      0.0),
        }
    )
