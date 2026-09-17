"""策略输出端点记录的落库（看板「得分 / 封板概率」两列的唯一产出落地）。

链路：策略计算任务（qsg-aggregation ``strategy-runtime``）→ 策略输出端点 →
``persist_strategy_scores`` → ``immutable.db.strategy_score`` → ``board.sources.load_strategy_scores``。

本文件只负责落库（消费契约层的输出方向，见 CONTEXT.md「消费契约层」）。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = "/nas/qsg_monitor/state/immutable.db"


def _resolve_db_path(db_path: str | None) -> str:
    """默认库路径优先取环境变量 IMMUTABLE_DB（与 service 其余模块一致）。"""
    return db_path or os.getenv("IMMUTABLE_DB", DEFAULT_DB_PATH)


def persist_strategy_scores(
    records: Iterable[dict[str, Any]],
    trade_date: str,
    db_path: str | None = None,
) -> int:
    """UPSERT 策略打分记录。

    每条记录字段：``ts_code`` / ``strategy_id`` / ``score`` / ``seal_prob``（后两者可空）。
    返回写入行数。
    """
    db_path = _resolve_db_path(db_path)
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    updated_at = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
    conn = sqlite3.connect(db_path, timeout=30)
    count = 0
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        for record in records:
            ts_code, strategy_id = record.get("ts_code"), record.get("strategy_id")
            if not ts_code or not strategy_id:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO strategy_score "
                "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    trade_date,
                    ts_code,
                    strategy_id,
                    record.get("score"),
                    record.get("seal_prob"),
                    updated_at,
                ),
            )
            count += 1
        conn.commit()
    finally:
        conn.close()
    logger.info("persist_strategy: scores=%d (%s)", count, trade_date)
    return count
