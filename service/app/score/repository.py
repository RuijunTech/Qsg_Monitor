"""SQLite repository for strategy scores and the visible board pool."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .types import ScorePrediction

CST = ZoneInfo("Asia/Shanghai")
logger = logging.getLogger(__name__)

BOARD_TABLES = (
    "first_board_auction_snapshot",
    "first_board_intraday_snapshot",
    "consecutive_auction_snapshot",
    "consecutive_intraday_snapshot",
    "tipping_mode_snapshot",
    "capacity_mode_snapshot",
    # 固定来源表也参与打分（monitor 拉取写入，待接口；回放不清空）。
    "user_strategy_snapshot",
)


class ScoreRepository:
    """Repository for ``strategy_score`` and board snapshot tables."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)

    def _connect_existing(self) -> sqlite3.Connection:
        if not self.db_path.is_file():
            raise FileNotFoundError(f"score database does not exist: {self.db_path}")
        return sqlite3.connect(self.db_path, timeout=30)

    def upsert_scores(
        self,
        trade_date: str,
        strategy_id: str,
        predictions: Sequence[ScorePrediction],
    ) -> int:
        if not predictions:
            return 0

        now = datetime.now(CST).isoformat(timespec="seconds")
        rows = [
            (
                trade_date,
                prediction.symbol,
                strategy_id,
                prediction.score,
                prediction.seal_prob,
                now,
            )
            for prediction in predictions
        ]
        conn = self._connect_existing()
        try:
            conn.executemany(
                "INSERT INTO strategy_score "
                "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(trade_date, ts_code, strategy_id) DO UPDATE SET "
                "score=excluded.score, seal_prob=excluded.seal_prob, "
                "updated_at=excluded.updated_at",
                rows,
            )
            conn.commit()
        finally:
            conn.close()
        return len(rows)

    def board_pool(self, trade_date: str) -> set[str]:
        """Return the union of symbols visible in the board snapshot tables."""
        out: set[str] = set()
        conn = self._connect_existing()
        try:
            # strategy_score is created by the service schema before scoring.
            # Its absence indicates a wrong database, not a legitimately empty board.
            conn.execute("SELECT 1 FROM strategy_score LIMIT 1").fetchone()

            for table in BOARD_TABLES:
                try:
                    out.update(
                        str(row[0])
                        for row in conn.execute(
                            f"SELECT DISTINCT ts_code FROM {table} WHERE trade_date = ?",
                            (trade_date,),
                        )
                    )
                except sqlite3.OperationalError as exc:
                    logger.debug("board table %s unavailable: %s", table, exc)
        finally:
            conn.close()
        return out
