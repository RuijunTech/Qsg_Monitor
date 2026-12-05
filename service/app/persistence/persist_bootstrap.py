"""盘前与竞价数据的落库（看板列 4/5/9/12/13 的产出落地）。

- ``persist_daily_limit``：Tushare ``limit_list_d``（昨日）→ ``daily_limit`` / ``consecutive_board``
- ``persist_stock_basic``：Tushare ``stock_basic`` → ``stock_basic``（名称）
- ``persist_auction_snapshot``：09:25 竞价快照 → ``auction_limit``

均为幂等 UPSERT，供看板按 trade_date 查询（历史日期也成立）。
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


def _now() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()


def _resolve_db_path(db_path: str | None) -> str:
    """默认库路径优先取环境变量 IMMUTABLE_DB（与 service 其余模块一致）。"""
    return db_path or os.getenv("IMMUTABLE_DB", DEFAULT_DB_PATH)


def _connect(db_path: str) -> sqlite3.Connection:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _invalidate_board_reads() -> None:
    """写库后清空看板跨轮次缓存（`app/board/sources.py::invalidate_board_reads`）。

    否则看板会继续用缓存里的旧名称/旧竞价（缓存默认 30s 兜底）。失败不影响落库。
    """
    try:
        from ..board.sources import invalidate_board_reads

        invalidate_board_reads()
    except Exception:  # noqa: BLE001
        logger.debug("persist_bootstrap: 清看板缓存失败", exc_info=True)


def persist_daily_limit(
    rows: Iterable[dict[str, Any]],
    trade_date: str,
    db_path: str | None = None,
) -> int:
    """落库昨日涨跌停（``limit`` 为 U/D/Z）。返回写入行数。

    ``trade_date`` 是**该数据所服务的交易日**（即看板 SSE ``data.date`` 的取值），
    不是涨停发生日：上午 09/16 看到的「昨日涨停」按 ``trade_date='20260916'`` 落库。
    """
    conn = _connect(_resolve_db_path(db_path))
    count = 0
    try:
        for row in rows:
            ts_code = row.get("ts_code")
            if not ts_code:
                continue
            limit_type = str(row.get("limit") or "")
            limit_times = row.get("limit_times")
            try:
                limit_times = int(limit_times) if limit_times is not None else 0
            except (TypeError, ValueError):
                limit_times = 0
            conn.execute(
                "INSERT OR REPLACE INTO daily_limit "
                "(trade_date, ts_code, limit_type, limit_times, close, name) VALUES (?, ?, ?, ?, ?, ?)",
                (trade_date, ts_code, limit_type, limit_times, row.get("close") or 0.0, row.get("name") or ""),
            )
            if limit_type == "U":
                conn.execute(
                    "INSERT OR REPLACE INTO consecutive_board "
                    "(trade_date, ts_code, limit_times, stage) VALUES (?, ?, ?, ?)",
                    (trade_date, ts_code, limit_times, f"昨日{limit_times}板"),
                )
            count += 1
        conn.commit()
    finally:
        conn.close()
    logger.info("persist_bootstrap: daily_limit=%d (%s)", count, trade_date)
    _invalidate_board_reads()
    return count


def persist_stock_basic(
    rows: Iterable[dict[str, Any]],
    db_path: str | None = None,
) -> int:
    """落库全市场股票名称（盘前加载一次）。返回写入行数。

    用 upsert 只更新名称/行业/状态列，**不触碰 ``lu_desc``**（异动原因由
    :func:`persist_lu_desc` 单独写入；不能再用 ``INSERT OR REPLACE``，否则
    删行重插会把已落库的 ``lu_desc`` 清空）。
    """
    conn = _connect(_resolve_db_path(db_path))
    count = 0
    try:
        for row in rows:
            ts_code, name = row.get("ts_code"), row.get("name")
            if not ts_code or not name:
                continue
            conn.execute(
                "INSERT INTO stock_basic (ts_code, name, industry, list_status, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(ts_code) DO UPDATE SET "
                "name=excluded.name, industry=excluded.industry, "
                "list_status=excluded.list_status, updated_at=excluded.updated_at",
                (ts_code, name, row.get("industry") or "", row.get("list_status") or "", _now()),
            )
            count += 1
        conn.commit()
    finally:
        conn.close()
    logger.info("persist_bootstrap: stock_basic=%d", count)
    _invalidate_board_reads()
    return count


def persist_lu_desc(
    rows: Iterable[dict[str, Any]],
    db_path: str | None = None,
) -> int:
    """落库异动原因（``stock_basic.lu_desc``）。返回实际更新行数。

    只 ``UPDATE`` 命中的 ``ts_code``（不清空其它行、不新增行）；``lu_desc``
    为空的跳过。数据源优先级（limit_list_ths → kpl_list）由调用方选好后传入。
    """
    conn = _connect(_resolve_db_path(db_path))
    count = 0
    try:
        for row in rows:
            ts_code, lu_desc = row.get("ts_code"), row.get("lu_desc")
            if not ts_code or not lu_desc:
                continue
            cur = conn.execute(
                "UPDATE stock_basic SET lu_desc = ? WHERE ts_code = ?",
                (str(lu_desc).strip(), ts_code),
            )
            count += cur.rowcount
        conn.commit()
    finally:
        conn.close()
    logger.info("persist_bootstrap: stock_basic.lu_desc=%d", count)
    _invalidate_board_reads()
    return count


def persist_auction_snapshot(
    snapshots: dict[str, dict[str, Any]],
    trade_date: str,
    db_path: str | None = None,
) -> int:
    """落库 09:25 竞价快照（竞价涨幅/竞价金额列的唯一来源）。返回写入行数。

    ``open_price`` = 09:25 撮合价（= 当日开盘价），盘中池排除判据用；旧内存快照没有
    该键时写 NULL（不拿买一价冒充）。
    """
    conn = _connect(_resolve_db_path(db_path))
    count = 0
    try:
        for ts_code, snap in snapshots.items():
            if not ts_code:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO auction_limit "
                "(trade_date, ts_code, bid_p, bid_v, upper_limit, open_price, time, pre_close, pct_chg, amount) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    trade_date,
                    ts_code,
                    snap.get("bid_p") or 0.0,
                    int(snap.get("bid_v") or 0),
                    snap.get("upper_limit") or 0.0,
                    snap.get("open_price"),
                    snap.get("time") or "",
                    snap.get("pre_close") or 0.0,
                    snap.get("pct_chg"),
                    snap.get("amount"),
                ),
            )
            count += 1
        conn.commit()
    finally:
        conn.close()
    logger.info("persist_bootstrap: auction_limit=%d (%s)", count, trade_date)
    _invalidate_board_reads()
    return count
