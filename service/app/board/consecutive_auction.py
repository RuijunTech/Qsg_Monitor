"""连板竞价05 取数（内部 builder；合并进看板 SSE 流（``broadcast.build_panels``））。

与「首板竞价01」**完全对称**，唯一差别是入池判据：**昨日涨停（`is_limit_up == 1`）**，
即上一个交易日是打板（连板），而非首板。

数据流：shm 行情快照 ──(0.5s 轮询，`quote/signal_ingest.py::_poll_loop`)──▶
``consecutive_auction_snapshot`` 表 ──▶ ``build_panels`` 只读表。

规则（见 docs/design/board/board-contract.md §6）：池 = 昨日涨停（`is_limit_up == 1`）；

- `09:15–09:20`：只观察，不判定入池；
- `09:20–09:30`：相对涨幅 ≥ 涨停幅度 × 0.7（10% 板→7%）才入池（不看封板概率）；
- 入池后只增不删（涨幅回落不移出）；
- `09:25–09:30` 撮合结算（含冻结列）；`>=09:30` 名单冻结、只更已入表行的实时列。

写入逻辑见 `_snapshot_common.write_auction_snapshot`。
"""
from __future__ import annotations

from typing import Any

from ._snapshot_common import build_rows as _build_rows
from ._snapshot_common import envelope, read_snapshots, write_auction_snapshot

TABLE = "consecutive_auction_snapshot"
TABLE_ID = "consecutive_auction"


def update_snapshot(trade_date: str, snapshots: dict[str, dict[str, Any]] | None = None) -> int:
    """读 shm 快照并 UPSERT 到表，返回处理行数。``snapshots`` 可注入（测试用）。"""
    if snapshots is None:
        snapshots = read_snapshots()
    if not snapshots:
        return 0
    return write_auction_snapshot(TABLE, trade_date, snapshots, lambda state: state == 1)


def build_rows(trade_date: str) -> list[dict[str, Any]]:
    return _build_rows(TABLE, trade_date, own_auction=True)


def build_panels(trade_date: str) -> dict[str, Any]:
    return envelope(trade_date, {TABLE_ID: build_rows(trade_date)})
