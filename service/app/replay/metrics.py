"""历史回放验证指标：打分与后续表现的相关性。"""

from collections import defaultdict
from typing import Dict, List

from .engine import ReplayRecord


def pearson(xs: List[float], ys: List[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mx = sum(xs) / n
    my = sum(ys) / n
    cov = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    vx = sum((x - mx) ** 2 for x in xs)
    vy = sum((y - my) ** 2 for y in ys)
    if vx == 0.0 or vy == 0.0:
        return 0.0
    return cov / (vx * vy) ** 0.5


def validate(records: List[ReplayRecord]) -> Dict[str, dict]:
    """按信号分组，计算打分与次日涨跌幅的相关性。

    - pearson：score 与 next_day_return 的皮尔逊相关系数（>0 表示打分有正向预测力）
    - top_minus_bottom：打分最高 1/4 与最低 1/4 的次日涨跌幅均值之差（价差）
    """
    by_signal: Dict[str, List[ReplayRecord]] = defaultdict(list)
    for r in records:
        if r.next_day_return is not None:
            by_signal[r.signal_id].append(r)

    out: Dict[str, dict] = {}
    for sid, recs in by_signal.items():
        recs = sorted(recs, key=lambda r: r.score)
        n = len(recs)
        if n < 4:
            out[sid] = {"count": n, "pearson": 0.0, "top_minus_bottom": 0.0}
            continue
        k = max(1, n // 4)
        bottom = recs[:k]
        top = recs[-k:]
        top_mean = sum(r.next_day_return for r in top) / k
        bottom_mean = sum(r.next_day_return for r in bottom) / k
        p = pearson(
            [r.score for r in recs],
            [r.next_day_return for r in recs],
        )
        out[sid] = {
            "count": n,
            "pearson": round(p, 4),
            "top_minus_bottom": round(top_mean - bottom_mean, 4),
        }
    return out
