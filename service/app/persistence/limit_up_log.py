"""首次事件日志表：每票每天第一条「触板」或「炸板」的 249 参数与模型分。

表结构见 ``persistence/schema.py::_LIMIT_UP_LOG_DDL``。一行 = (trade_date, ts_code,
event_type)，``event_type`` 只有两类：

- ``first_touch``：首次触板（``price >= upper_limit``）；
- ``first_break``：首次触板之后的第一次炸板（``price < upper_limit``）。

249 个参数序列化成**一个 JSON 文本**（``features_text``），key 为 ``signal.field``
（与 ``app.score.pkl249.feature_map.SPECS`` 的 ``row_key`` 一致，顺序即模型输入顺序）。

写入方有两段（都在收盘）：``audit/snapshot_import.py`` 从盘中快照表
按 seal_prob 阈值建 ``first_touch`` 行（阶段 1.2），``audit/close_fill.py`` 再用
收盘因子段覆盖 249 参数与分数（阶段 1.5，``eval_mode='close'``）。
盘中 ``audit/live_audit.py`` **不再**写这张表（只写 jsonl 审计日志）。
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

#: 合法的事件类型；与 ``schema._LIMIT_UP_LOG_DDL`` 的 PK 语义一致。
EVENT_FIRST_TOUCH = "first_touch"
EVENT_FIRST_BREAK = "first_break"
EVENT_TYPES = (EVENT_FIRST_TOUCH, EVENT_FIRST_BREAK)

#: 一行里 249 参数/分数的取数口径。
#: - ``event``：触板/炸板那一刻的因子段（可能不完整）；
#: - ``close``：收盘快照（``saw_close`` 成立后统一填充，完整且可复现）。
EVAL_MODE_EVENT = "event"
EVAL_MODE_CLOSE = "close"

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
    """写一条首次事件日志；同 ``(trade_date, ts_code, event_type)`` 已存在则保留第一条。

    ``record["event_type"]`` 必须是 :data:`EVENT_TYPES` 之一（缺省/非法值拒写，避免把
    炸板行默默写成触板行）。

    返回 True = 本次插入；False = 已存在、类型非法或写入失败（失败只记日志，不阻断审计）。
    """
    trade_date = str(record.get("trade_date") or "")
    ts_code = str(record.get("ts_code") or "")
    event_type = str(record.get("event_type") or "")
    if not trade_date or not ts_code:
        return False
    if event_type not in EVENT_TYPES:
        logger.warning(
            "limit_up_log: 非法 event_type=%r（%s %s），跳过",
            event_type, trade_date, ts_code,
        )
        return False
    tick_time = str(record.get("tick_time") or "")
    values = (
        trade_date,
        ts_code,
        event_type,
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
        str(record.get("eval_at") or record.get("logged_at") or datetime.now(_TZ).isoformat()),
        str(record.get("eval_mode") or EVAL_MODE_EVENT),
    )
    try:
        conn = sqlite3.connect(_db_path(db_path), timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        try:
            cur = conn.execute(
                f"INSERT OR IGNORE INTO {TABLE} "
                "(trade_date, ts_code, event_type, name, tick_time, tick_ns, price, "
                " upper_limit, pre_close, pct_chg, model_id, model_version, seal_prob, "
                " feature_ts_event_ns, feature_count, feature_missing, features_text, "
                " created_at, eval_at, eval_mode) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                values,
            )
            conn.commit()
            return bool(cur.rowcount)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("limit_up_log: 写入首次事件日志失败 %s %s %s：%s", trade_date, ts_code, event_type, exc)
        return False


def reset_limit_up_log(
    trade_date: str, db_path: str | Path | None = None
) -> int:
    """清空指定交易日的首次事件日志（回放重跑时调用），返回删除行数。"""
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
        logger.warning("limit_up_log: 清空 %s 首次事件日志失败：%s", trade_date, exc)
        return 0


def _now_iso() -> str:
    return datetime.now(_TZ).isoformat()


def update_limit_up_log_close(
    db_path: str | Path | None,
    trade_date: str,
    payloads: "list[Mapping[str, Any]]",
) -> tuple[int, int]:
    """收盘快照**批量覆盖**当日各票的 249 参数与分数（只 UPDATE，不 INSERT）。

    并发约束（收盘填充与事件写入是两个写者）：

    - **只 UPDATE**：行必须由事件写入（``INSERT OR IGNORE``）先创建；填充永远
      不会凭空造出一条没有触板/炸板元数据的行。
    - **单事务 + ``BEGIN IMMEDIATE``**：与 backend 进程的写入串行化，配合
      ``busy_timeout`` 避免 ``database is locked``。
    - **幂等**：同一份因子段重跑，结果逐位相同（watcher 失败重试也安全）。
    - 按 ``(trade_date, ts_code)`` 更新：同票的 ``first_touch`` / ``first_break``
      两行共用同一份收盘快照。

    返回 ``(更新行数, 未命中的票数)``；未命中说明事件行还没落库，调用方应延后重试。
    """
    if not payloads:
        return (0, 0)
    now = _now_iso()
    conn = sqlite3.connect(_db_path(db_path), timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("BEGIN IMMEDIATE")
        updated = 0
        missing = 0
        try:
            for payload in payloads:
                cur = conn.execute(
                    f"UPDATE {TABLE} SET seal_prob = ?, features_text = ?, "
                    " feature_count = ?, feature_missing = ?, feature_ts_event_ns = ?, "
                    " model_id = COALESCE(NULLIF(?, ''), model_id), "
                    " model_version = COALESCE(NULLIF(?, ''), model_version), "
                    " eval_at = ?, eval_mode = ? "
                    "WHERE trade_date = ? AND ts_code = ?",
                    (
                        _num(payload.get("score")),
                        _features_text(payload),
                        int(payload.get("feature_count") or 0),
                        int(payload.get("feature_missing") or 0),
                        int(payload.get("feature_ts_event_ns") or 0) or None,
                        str(payload.get("model_id") or ""),
                        str(payload.get("model_version") or ""),
                        now,
                        EVAL_MODE_CLOSE,
                        str(trade_date),
                        str(payload.get("ts_code") or ""),
                    ),
                )
                if cur.rowcount:
                    updated += cur.rowcount
                else:
                    missing += 1
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    finally:
        conn.close()
    return (updated, missing)
