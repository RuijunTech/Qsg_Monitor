"""龙头评分引擎：题材内股票综合打分并排名。

Exports:
    DEFAULT_WEIGHTS  — 12 维初始权重字典（全局可覆盖）
    ScoringEngine    — .score_sector() / .set_weights()

Dimension map:
    D1  pct_today      当日涨幅 %
    D2  amount_today   当日成交金额
    D3  turnover       当日换手率
    D4  seal_amount    封单金额
    D5  touch_time     首次触板时间（越早越高）
    D6  seal_state     封板状态（已是 [0,1]，跳过归一化）
    D7  lu_days        昨日连板天数
    D8  pct_1d         昨日涨跌幅
    D9  pct_3d         近3日复利涨幅
    D10 pct_5d         近5日复利涨幅
    D11 amount_trend   5日成交金额趋势（线性斜率 → [0,1]）
    D12 mv_inv         流通市值倒数（越小越高）
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .hist_cache import HistCache
    from .realtime import RealtimeCache


# ── 默认权重 ──────────────────────────────────────────────────────────────────

DEFAULT_WEIGHTS: dict[str, float] = {
    "D1_pct_today":     1.0,
    "D2_amount_today":  1.0,
    "D3_turnover":      0.5,
    "D4_seal_amount":   1.5,
    "D5_touch_time":    2.0,
    "D6_seal_state":    2.0,
    "D7_lu_days":       1.5,
    "D8_pct_1d":        0.5,
    "D9_pct_3d":        0.5,
    "D10_pct_5d":       0.5,
    "D11_amount_trend": 0.5,
    "D12_mv_inv":       0.5,
}

# 封板状态映射（炸板×N / 回封(炸N次) 用前缀匹配）
_SEAL_SCORE: dict[str, float] = {
    "首封":    1.0,
    "回封":    0.7,
    "触板未封": 0.3,
    "炸板":    0.1,
    "未触板":  0.0,
}


# ── 工具函数 ──────────────────────────────────────────────────────────────────

def _touch_time_score(t: str) -> float:
    """触板时间越早分越高。竞价涨停=1.0，未触板=0.0。"""
    if not t:
        return 0.0
    hm = t[:8]  # "HH:MM:SS"
    if hm < "09:25:00":  return 1.0   # 竞价涨停
    if hm < "09:30:00":  return 0.95
    if hm < "10:00:00":  return 0.80
    if hm < "11:00:00":  return 0.60
    if hm < "13:30:00":  return 0.40
    return 0.20


def _normalize(vals: list[float]) -> list[float]:
    """题材内 min-max 归一化到 [0,1]；全相同时返回 0.5。"""
    mn, mx = min(vals), max(vals)
    if mx == mn:
        return [0.5] * len(vals)
    span = mx - mn
    return [(v - mn) / span for v in vals]


def _amount_trend(amounts: list[float]) -> float:
    """近5日成交量线性斜率，归一化到 [-1, 1]。

    斜率用均值归一化：slope / mean_y，再 clip 到 [-1, 1]。
    列表长度 < 2 或全为0时返回 0.0。
    """
    n = len(amounts)
    if n < 2 or max(amounts) == 0:
        return 0.0
    xs = list(range(n))
    mean_x = sum(xs) / n
    mean_y = sum(amounts) / n
    num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, amounts))
    den = sum((x - mean_x) ** 2 for x in xs)
    if den == 0:
        return 0.0
    slope = num / den
    norm = slope / mean_y if mean_y > 0 else 0.0
    return max(-1.0, min(1.0, norm))


def _seal_score(seal_state: str) -> float:
    """封板状态 → [0,1] 分数；炸板×N / 回封(炸N次) 用前缀匹配。"""
    for prefix, score in _SEAL_SCORE.items():
        if seal_state.startswith(prefix):
            return score
    return 0.0


# ── ScoringEngine ─────────────────────────────────────────────────────────────

@dataclass
class ScoringEngine:
    """题材龙头综合评分引擎。

    Args:
        hist_cache:  HistCache 实例（提供 .get(ts_code) → StockHist | None）
        rt_cache:    RealtimeCache 实例（提供 .get(ts_code) → StockRealtime | None）
    """

    hist_cache: "HistCache"
    rt_cache:   "RealtimeCache"
    _weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_WEIGHTS), init=False
    )

    def set_weights(self, w: dict[str, float]) -> None:
        """更新全局权重（完整替换）。"""
        self._weights = dict(w)

    def score_sector(self, ts_code: str, members: list[str]) -> list[dict]:
        """计算题材内所有成分股的龙头评分并返回降序排名。

        Args:
            ts_code:  题材代码（仅用于标识，不影响计算）
            members:  成分股 ts_code 列表

        Returns:
            list[dict] 降序排列，每项包含：
                ts_code, score, rank, detail（各维度归一化值）
        """
        raw_dims = _collect_raw_dims(members, self.hist_cache, self.rt_cache)
        norm_dims = _normalize_dims(raw_dims)
        return _build_rankings(members, norm_dims, self._weights)


# ── 私有计算层 ────────────────────────────────────────────────────────────────

def _collect_raw_dims(
    members: list[str],
    hist_cache: "HistCache",
    rt_cache: "RealtimeCache",
) -> dict[str, list[float]]:
    """为每个成分股采集12维原始值（未归一化）。"""
    dims: dict[str, list[float]] = {k: [] for k in DEFAULT_WEIGHTS}

    for con in members:
        hist = hist_cache.get(con)
        rt   = rt_cache.get(con)
        _append_dims(dims, hist, rt)

    return dims


def _append_dims(
    dims: dict[str, list[float]],
    hist: object | None,
    rt: object | None,
) -> None:
    """从单只股票的 hist/rt 对象提取12维原始值并追加到 dims。"""
    pct_today    = getattr(rt,   "pct_chg_today",   0.0)
    # TODO: amount_today/turnover_today 依赖 QuoteTick.acc_turover（Task 4 后续）
    # 当前恒为 0.0，D2/D3 维度实际不参与排名（均 0.5 常数）
    amount_today = getattr(rt,   "amount_today",     0.0)
    turnover     = getattr(rt,   "turnover_today",   0.0)
    seal_amt     = getattr(rt,   "seal_amount",      0.0)
    touch_time   = getattr(rt,   "first_touch_time", "")
    seal_state   = getattr(rt,   "seal_state",       "未触板")
    lu_days      = getattr(hist, "lu_days",          0)
    pct_1d       = getattr(hist, "pct_chg_1d",       0.0)
    pct_3d       = getattr(hist, "pct_chg_3d",       0.0)
    pct_5d       = getattr(hist, "pct_chg_5d",       0.0)
    amounts_hist = getattr(hist, "amount",           [0.0] * 5)
    float_mv     = getattr(hist, "float_mv",         1e8)

    dims["D1_pct_today"].append(float(pct_today))
    dims["D2_amount_today"].append(float(amount_today))
    dims["D3_turnover"].append(float(turnover))
    dims["D4_seal_amount"].append(float(seal_amt))
    dims["D5_touch_time"].append(_touch_time_score(str(touch_time)))
    dims["D6_seal_state"].append(_seal_score(str(seal_state)))
    dims["D7_lu_days"].append(float(lu_days))
    dims["D8_pct_1d"].append(float(pct_1d))
    dims["D9_pct_3d"].append(float(pct_3d))
    dims["D10_pct_5d"].append(float(pct_5d))
    trend = (_amount_trend(list(amounts_hist)) + 1.0) / 2.0  # [-1,1]→[0,1]
    dims["D11_amount_trend"].append(trend)
    dims["D12_mv_inv"].append(1.0 / max(float(float_mv), 1e4))


def _normalize_dims(dims: dict[str, list[float]]) -> dict[str, list[float]]:
    """对12维分别做题材内归一化。

    D6_seal_state 已是语义化 [0,1]（spec 要求跳过归一化），直接透传，
    保留"首封=1.0/回封=0.7/..."的绝对语义，不因题材内相对差异被拉伸。
    D12_mv_inv 先取倒数再归一化（倒数在 _append_dims 中已完成）。
    """
    result: dict[str, list[float]] = {}
    for k, vals in dims.items():
        if k == "D6_seal_state":
            result[k] = vals  # 跳过归一化，保留绝对语义
        else:
            result[k] = _normalize(vals)
    return result


def _build_rankings(
    members: list[str],
    norm_dims: dict[str, list[float]],
    weights: dict[str, float],
) -> list[dict]:
    """加权求和 → 排序 → 构建返回结构。"""
    scored: list[tuple[str, float, dict]] = []

    for i, con in enumerate(members):
        detail: dict[str, float] = {}
        total = 0.0
        for k, w in weights.items():
            v = norm_dims[k][i]
            detail[k] = round(v, 4)
            total += v * w
        scored.append((con, total, detail))

    scored.sort(key=lambda x: x[1], reverse=True)

    return [
        {"ts_code": con, "score": round(score, 4), "rank": rank, "detail": detail}
        for rank, (con, score, detail) in enumerate(scored, 1)
    ]
