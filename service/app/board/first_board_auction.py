"""首板竞价01 取数（内部 builder；HTTP 路由见 ``router.py``）。

数据流：shm 行情快照 ──(0.5s 轮询，`quote/signal_ingest.py::_poll_loop`)──▶
``first_board_auction_snapshot`` 表 ──▶ ``build_panels`` 只读表。

规则（见 docs/design/board/board-contract.md §6）：池 = 昨日未涨停（`is_limit_up == 0`）∧ 竞价价 ≥ 涨停价；
`09:15–09:25` 实时观察列表（触涨停入池、跌出涨停不移出）、
`09:25–09:30` 撮合结算（含冻结列）、
`>=09:30` 名单冻结、只更已入表行的实时列。写入逻辑见 `_snapshot_common`。
池判据：`stock_last_limit.is_limit_up == 0`（昨日未涨停）∧ 竞价价 ≥ 涨停价。
"""
from __future__ import annotations

from typing import Any

from ._snapshot_common import build_rows as _build_rows
from ._snapshot_common import envelope, read_snapshots, write_auction_snapshot

TABLE = "first_board_auction_snapshot"
TABLE_ID = "first_board_auction"


def update_snapshot(trade_date: str, snapshots: dict[str, dict[str, Any]] | None = None) -> int:
    """读 shm 快照并 UPSERT 到表，返回处理行数。``snapshots`` 可注入（测试用）。"""
    if snapshots is None:
        snapshots = read_snapshots()
    if not snapshots:
        return 0
    return write_auction_snapshot(TABLE, trade_date, snapshots, lambda state: state == 0, align_price=True)


def build_rows(trade_date: str) -> list[dict[str, Any]]:
    return _build_rows(TABLE, trade_date, own_auction=True)


def build_panels(trade_date: str) -> dict[str, Any]:
    return envelope(trade_date, {TABLE_ID: build_rows(trade_date)})
