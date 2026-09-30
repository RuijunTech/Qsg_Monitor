"""翘板模式04 取数（内部 builder；合并进看板 SSE 流（``broadcast.build_panels``））。

**定义**：今日曾跌停（`low <= 跌停价`）∧ 已撬开（最新价 > 跌停价）。

**数据源**：Python tick 流（挂在 `main.py::_consume_tick`，逐 tick）。原因：shm 快照槽
（Rust `MarketSnapshotStore`）**没有 `lower_limit`/`low`**，只有 `QuoteTick` 有；挂在逐 tick
还顺带拿到 `acc_turover`，所以本表 `#9 金额` 是**真值**（不受 P2 影响）。

**表** `tipping_mode_snapshot`：**实时视图**——满足判据才有行，不满足即 DELETE；
`#1 时间` = 实时 tick 时间；无冻结列；`#12/#13` 为预留列（恒 null）。
"""
from __future__ import annotations

import logging
from typing import Any

from ._snapshot_common import build_rows as _build_rows
from ._snapshot_common import connect, envelope, number, pct_chg
from ..quote.codes import to_ts_code

logger = logging.getLogger(__name__)

TABLE = "tipping_mode_snapshot"
STRATEGY_ID = "tipping_mode"
# 价格比较容差（价格最小变动 0.01，f32→f64 转换可能有尾差）
_EPS = 1e-6

# 当日已入表集合（免逐 tick SELECT）；换日/换回放（trade_date 变）时重置
_active: set[str] = set()
_active_date: str = ""


def update_tick(trade_date: str, tick: Any) -> None:
    """逐 tick 维护翘板表：满足判据 UPSERT，不满足且已入表则 DELETE。"""
    global _active_date
    if trade_date != _active_date:
        _active.clear()
        _active_date = trade_date

    code = str(getattr(tick, "code", "") or "")
    try:
        ts_code = to_ts_code(code)
    except ValueError:
        return

    lower_limit = number(getattr(tick, "lower_limit", None))
    price = number(getattr(tick, "price", None))
    low = number(getattr(tick, "low", None))
    qualifies = (
        lower_limit is not None
        and lower_limit > 0
        and price is not None
        and price > 0
        and low is not None
        and low <= lower_limit + _EPS  # 今日曾跌停
        and price > lower_limit + _EPS  # 已撬开
    )

    if not qualifies:
        if ts_code in _active:
            conn = connect()
            try:
                conn.execute(
                    f"DELETE FROM {TABLE} WHERE trade_date=? AND ts_code=?", (trade_date, ts_code)
                )
                conn.commit()
            finally:
                conn.close()
            _active.discard(ts_code)
        return

    conn = connect()
    try:
        conn.execute(
            f"INSERT INTO {TABLE} (trade_date, ts_code, time, pct_chg, amount, price) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(trade_date, ts_code) DO UPDATE SET "
            "time=excluded.time, pct_chg=excluded.pct_chg, amount=excluded.amount, price=excluded.price",
            (
                trade_date,
                ts_code,
                str(getattr(tick, "time", "") or "")[:8],
                pct_chg(price, number(getattr(tick, "pre_close", None))),
                number(getattr(tick, "acc_turover", None)),
                price,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    _active.add(ts_code)


def build_rows(trade_date: str) -> list[dict[str, Any]]:
    return _build_rows(TABLE, STRATEGY_ID, trade_date)


def build_panels(trade_date: str) -> dict[str, Any]:
    return envelope(trade_date, {STRATEGY_ID: build_rows(trade_date)})
