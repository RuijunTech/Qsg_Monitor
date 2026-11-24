"""用户策略表取数（固定来源，单表分区）。

数据流（本期）：``user_strategy_snapshot``（手工/测试数据）──▶ ``build_panels`` 只读表
──▶ 看板 SSE 每拍（默认 0.5s）广播。
数据流（接口就绪后）：monitor 拉取名单 → 单事务 ``DELETE 当日 + INSERT`` → 0.5s shm 更新行情
→ 同一读链路（见 ``docs/design/board/board-contract.md`` §3 写入契约）。

与 6 张策略表的差异：
- 来源**固定**：没有池规则 / 没有写入窗口；写入链路待外部接口（本期未实现）；
- **不受** ``seal_prob`` 展示门槛与已入板 latch 限制（见
  ``_snapshot_common.SEAL_PROB_EXEMPT_TABLES``）；
- 回放切换时**不清空**（不加入 ``sources.BOARD_SNAPSHOT_TABLES``）；
- 参与打分池（``score.repository.BOARD_TABLES`` / ``scoring.multi_contracts.BOARD_POOL_TABLES``）。
"""
from __future__ import annotations

from typing import Any

from ._snapshot_common import (
    AUCTION_END_NS,
    SnapshotBatch,
    aligned_price_of,
    build_rows as _build_rows,
    coerce_batch,
    envelope,
)

TABLE = "user_strategy_snapshot"
TABLE_ID = "user_strategy"


def build_rows(trade_date: str) -> list[dict[str, Any]]:
    """读表 → 与 6 张表同构的行；竞价两列取自 ``auction_limit``（不是表内列）。"""
    return _build_rows(TABLE, trade_date, own_auction=False)


def build_panels(trade_date: str) -> dict[str, Any]:
    return envelope(trade_date, {TABLE_ID: build_rows(trade_date)})


def update_snapshot(
    trade_date: str,
    snapshots: dict[str, dict[str, Any]] | SnapshotBatch | None = None,
) -> int:
    """实时列刷新：只更新**已在名单内**的行（固定来源，无池判定、不新增）。

    名单由外部维护（monitor 接口 / 手工插入）；本函数把 shm 快照的
    ``pct_chg/amount/price`` 刷进已入名单的行，``time`` 冻结在入名单时刻
    （与盘中表口径一致）。``>=09:30`` 才写：竞价窗口的价格走
    ``auction_limit`` 两列（见 build_rows 的 ``own_auction=False``）。
    """
    batch, owned = coerce_batch(trade_date, snapshots)
    written = 0
    try:
        existing = batch.existing(TABLE)
        if existing:
            conn = batch.conn
            for ts_code, tick_ns, price, _pre_close, amount, bid_p1, _bid_v1, _upper, pct in batch.rows:
                if tick_ns < AUCTION_END_NS or ts_code not in existing:
                    continue
                if price is None or price <= 0:
                    continue  # 无有效价：不动已入表行（停牌/空槽）
                conn.execute(
                    f"UPDATE {TABLE} SET pct_chg=?, amount=?, price=? "
                    "WHERE trade_date=? AND ts_code=?",
                    (pct, amount, aligned_price_of(tick_ns, price, bid_p1), trade_date, ts_code),
                )
                written += 1
        return written
    finally:
        if owned:
            batch.commit()
            batch.close()
