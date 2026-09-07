"""历史回放数据装载：从日频记录构建快照 + 次日涨跌幅。

M8 骨架：从 Tushare SQLite 查询的日频记录（列表 dict）构建快照；
真实 OSS/Parquet 长周期数据源在后续里程碑接入。
"""

from collections import defaultdict
from typing import Dict, List

from .engine import HistoricalSnapshot

FLOAT_FIELDS = ("open", "close", "high", "low", "prev_close", "volume", "turnover_rate", "pct_change")


def build_snapshots(daily_records: List[dict]) -> List[HistoricalSnapshot]:
    """按 (symbol, trade_date) 排序，次日涨跌幅 = 下一日 close 相对当日 close 的变化。"""
    daily_records = sorted(
        daily_records,
        key=lambda r: (str(r.get("symbol", "")), str(r.get("trade_date", ""))),
    )
    by_symbol: Dict[str, List[dict]] = defaultdict(list)
    for r in daily_records:
        by_symbol[str(r.get("symbol", ""))].append(r)

    snapshots: List[HistoricalSnapshot] = []
    for symbol, recs in by_symbol.items():
        for i, r in enumerate(recs):
            nxt = recs[i + 1] if i + 1 < len(recs) else None
            next_ret = None
            if nxt is not None:
                cur_close = r.get("close")
                next_close = nxt.get("close")
                if cur_close and next_close:
                    next_ret = (next_close - cur_close) / cur_close
            fields = {
                k: v
                for k, v in r.items()
                if k in FLOAT_FIELDS and isinstance(v, (int, float)) and v is not None
            }
            snapshots.append(
                HistoricalSnapshot(
                    symbol=symbol,
                    date=str(r.get("trade_date", "")),
                    fields=fields,
                    next_day_return=next_ret,
                )
            )
    return snapshots
