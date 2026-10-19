"""容量模式02 取数（内部 builder；合并进看板 SSE 流（``broadcast.build_panels``））。

**定义**：流通市值 ≥ 50 亿 **∧** 昨日成交额 ≥ 5 亿 **∧** 今日涨幅 ≥ 7%（**不要求今日有板**）。

**数据源**：shm 全市场快照（最新价/涨幅）＋ HistCache（流通市值、昨日成交额——后者按
`limit_date`（昨交易日）精确取，见 `sector/hist_cache.py::StockHist.prev_amount`）。

**表** `capacity_mode_snapshot`：**只增不删**——当日曾满足三条件即留表，之后不满足也不删除；
`#1 时间` = 实时 tick 时间；`#9 金额` = shm `amount(170)`（当前恒 0.0）；无冻结列；`#12/#13` 预留 null。
"""
from __future__ import annotations

import os
from typing import Any

from ._snapshot_common import (
    build_rows as _build_rows,
)
from ._snapshot_common import coerce_batch, envelope, ns_to_hms, read_snapshots

TABLE = "capacity_mode_snapshot"
TABLE_ID = "capacity_mode"
# 阈值（可用环境变量覆盖）
FLOAT_MV_MIN = float(os.getenv("BOARD_CAPACITY_FLOAT_MV", "5e9"))  # 流通市值 50 亿元
PREV_AMOUNT_MIN = float(os.getenv("BOARD_CAPACITY_AMOUNT", "5e8"))  # 昨日成交额 5 亿元
PCT_CHG_MIN = float(os.getenv("BOARD_CAPACITY_PCT_CHG", "7"))  # 今日涨幅 ≥ 7%


def update_snapshot(trade_date: str, snapshots: dict[str, Any] | None = None) -> int:
    """扫 shm 全市场快照，按三条件维护容量表（只增不删：满足即 UPSERT，已入表者不满足时继续更新实时列；`time` 冻结在首次入池）。

    ``snapshots`` 可以是快照字典（测试/单表调用），也可以是 ``_snapshot_common.SnapshotBatch``
    ——后者由一轮 5 表共用，共享列/连接/commit 都只做一次。
    """
    if snapshots is None:
        snapshots = read_snapshots()
    if not snapshots:
        return 0

    batch, owned = coerce_batch(trade_date, snapshots)
    written = 0
    try:
        float_mv = batch.float_mv  # 元
        prev_amount = batch.prev_amount  # 元（昨日成交额）
        conn = batch.conn
        existing = batch.existing(TABLE)
        for ts_code, tick_ns, price, _pre_close, amount, _bid_p1, _bid_v1, _upper, value in batch.rows:
            qualifies = (
                (float_mv.get(ts_code) or 0.0) >= FLOAT_MV_MIN
                and (prev_amount.get(ts_code) or 0.0) >= PREV_AMOUNT_MIN
                and value is not None
                and value >= PCT_CHG_MIN
            )
            if qualifies:
                conn.execute(
                    f"INSERT INTO {TABLE} (trade_date, ts_code, time, pct_chg, amount, price) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(trade_date, ts_code) DO UPDATE SET "
                    "pct_chg=excluded.pct_chg, amount=excluded.amount, price=excluded.price",
                    (trade_date, ts_code, ns_to_hms(tick_ns), value, amount, price),
                )
                existing.add(ts_code)
                written += 1
            elif ts_code in existing and price is not None and price > 0:
                # 只增不删：跌出三条件也不删除，继续更新实时列
                conn.execute(
                    f"UPDATE {TABLE} SET pct_chg=?, amount=?, price=? "
                    "WHERE trade_date=? AND ts_code=?",
                    (value, amount, price, trade_date, ts_code),
                )
                written += 1
        return written
    finally:
        if owned:
            batch.commit()
            batch.close()


def build_rows(trade_date: str) -> list[dict[str, Any]]:
    return _build_rows(TABLE, trade_date)


def build_panels(trade_date: str) -> dict[str, Any]:
    return envelope(trade_date, {TABLE_ID: build_rows(trade_date)})
