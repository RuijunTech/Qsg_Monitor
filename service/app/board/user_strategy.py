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

from ._snapshot_common import build_rows as _build_rows
from ._snapshot_common import envelope

TABLE = "user_strategy_snapshot"
TABLE_ID = "user_strategy"


def build_rows(trade_date: str) -> list[dict[str, Any]]:
    """读表 → 与 6 张表同构的行；竞价两列取自 ``auction_limit``（不是表内列）。"""
    return _build_rows(TABLE, trade_date, own_auction=False)


def build_panels(trade_date: str) -> dict[str, Any]:
    return envelope(trade_date, {TABLE_ID: build_rows(trade_date)})
