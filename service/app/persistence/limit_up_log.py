"""首次涨停日志表：每票每天第一条触板 tick 的 249 参数与模型分。

表结构见 ``persistence/schema.py::limit_up_first_log``；249 个参数序列化成
**一个 JSON 文本**（``features_text``），key 为 ``signal.field``（与
``app.score.pkl249.feature_map.SPECS`` 的 ``row_key`` 一致，顺序即模型输入顺序）。

写入方是 ``audit/live_audit.py``（触板 tick 触发、现算模型分），因此这里的
``seal_prob`` 与 ``features_text`` 来自**同一份因子行**。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger(__name__)

TABLE = "limit_up_first_log"
_TZ = timezone(timedelta(hours=8))


def _db_path(db_path: str | Path | None = None) -> str:
    if db_path is not None:
        return str(db_path)
    return os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db")


def _num(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _hms_to_ns(text: Any) -> int | None:
    """``HH:MM:SS[.mmm]`` → 当日纳秒；空/非法返回 None。"""
    try:
        hms, _, frac = str(text or "").partition(".")
        hour, minute, second = (int(part) for part in hms.split(":"))
        ms = int((frac + "000")[:3]) if frac else 0
        return ((hour * 3600 + minute * 60 + second) * 1000 + ms) * 1_000_000
    except (TypeError, ValueError):
        return None


def _features_text(record: Mapping[str, Any]) -> str:
    features = record.get("features")
    if not isinstance(features, Mapping):
        return "null"
    try:
        return json.dumps(
            dict(features), ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
    except (TypeError, ValueError) as exc:
        logger.warning("limit_up_log: 249 参数序列化失败：%s", exc)
        return "null"


def write_limit_up_log(
    db_path: str | Path | None, record: Mapping[str, Any]
) -> bool:
    """写一条首次涨停日志；``(trade_date, ts_code)`` 已存在则保留第一条。

    返回 True = 本次插入；False = 已存在或写入失败（失败只记日志，不阻断审计）。
    """
    trade_date = str(record.get("trade_date") or "")
    ts_code = str(record.get("ts_code") or "")
    if not trade_date or not ts_code:
        return False
    tick_time = str(record.get("tick_time") or "")
    values = (
        trade_date,
        ts_code,
        str(record.get("name") or ""),
        tick_time,
        _hms_to_ns(tick_time),
        _num(record.get("price")),
        _num(record.get("upper_limit")),
        _num(record.get("pre_close")),
        _num(record.get("pct_chg")),
        str(record.get("model_id") or ""),
        str(record.get("model_version") or ""),
        _num(record.get("score")),
        int(record.get("feature_ts_event_ns") or 0) or None,
        int(record.get("feature_count") or 0),
        int(record.get("feature_missing") or 0),
        _features_text(record),
        str(record.get("logged_at") or datetime.now(_TZ).isoformat()),
    )
    try:
        conn = sqlite3.connect(_db_path(db_path), timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            cur = conn.execute(
                f"INSERT OR IGNORE INTO {TABLE} "
                "(trade_date, ts_code, name, tick_time, tick_ns, price, upper_limit, "
                " pre_close, pct_chg, model_id, model_version, seal_prob, "
                " feature_ts_event_ns, feature_count, feature_missing, features_text, "
                " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                values,
            )
            conn.commit()
            return bool(cur.rowcount)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("limit_up_log: 写入首次涨停日志失败 %s %s：%s", trade_date, ts_code, exc)
        return False


def reset_limit_up_log(
    trade_date: str, db_path: str | Path | None = None
) -> int:
    """清空指定交易日的首次涨停日志（回放重跑时调用），返回删除行数。"""
    if not trade_date:
        return 0
    try:
        conn = sqlite3.connect(_db_path(db_path), timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            cur = conn.execute(f"DELETE FROM {TABLE} WHERE trade_date = ?", (trade_date,))
            conn.commit()
            return int(cur.rowcount or 0)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("limit_up_log: 清空 %s 首次涨停日志失败：%s", trade_date, exc)
        return 0
