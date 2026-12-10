"""连板盘中06 取数（内部 builder；合并进看板 SSE 流（``broadcast.build_panels``））。

与「首板盘中03」**完全对称**，唯一差别是入池判据：**昨日涨停（`is_limit_up == 1`）**。

数据流：shm 行情快照 ──(0.5s 轮询，`quote/signal_ingest.py::_poll_loop`)──▶
``consecutive_intraday_snapshot`` 表 ──▶ ``build_panels`` 只读表。

规则（见 docs/design/board/board-contract.md §6）：**实时视图**——`tick_time >= 09:31`（`INTRADAY_START_NS`；09:30 那拍是竞价撮合尾巴，不入盘中池）且
（`price >= 涨停价`（触板通道）或「距涨停价 ≤3% 且 `seal_prob >= 门槛`」（分数驱动通道；
代码默认 0.8，当前 `.env.dev` = 0.837383）），
且昨日涨停；炸板不删（只增不删）；无冻结列。写入逻辑见 `_snapshot_common`。
池判据：`stock_last_limit.is_limit_up == 1`（昨日涨停）。

**排除**：与「首板盘中03」完全对称——竞价涨停 ∧ 开盘即涨停的标的（一字板 / 开盘封板）
不入池（判据 `sources.load_auction_open_limit`，见 §6）。
"""
from __future__ import annotations

from typing import Any

from ._snapshot_common import build_rows as _build_rows
from ._snapshot_common import envelope, read_snapshots, write_intraday_snapshot

TABLE = "consecutive_intraday_snapshot"
TABLE_ID = "consecutive_intraday"


def update_snapshot(
    trade_date: str,
    snapshots: dict[str, dict[str, Any]] | None = None,
    seal_probs: Mapping[str, float] | None = None,
) -> int:
    """读 shm 快照并维护盘中表（满足即 UPSERT，不满足即 DELETE），返回处理行数。"""
    if snapshots is None:
        snapshots = read_snapshots()
    if not snapshots:
        return 0
    return write_intraday_snapshot(
        TABLE, trade_date, snapshots, lambda state: state == 1,
        align_price=True, seal_probs=seal_probs,
    )


def build_rows(trade_date: str) -> list[dict[str, Any]]:
    return _build_rows(TABLE, trade_date)


def build_panels(trade_date: str) -> dict[str, Any]:
    return envelope(trade_date, {TABLE_ID: build_rows(trade_date)})
