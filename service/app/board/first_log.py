"""`limit_up_first_log` 的只读查询：按交易日列出「首次触板 / 首次炸板」日志。

表由 ``persistence/limit_up_log.py`` 写入（一行 = trade_date × ts_code × event_type），
249 个参数整体序列化在 ``features_text``。本模块只服务 ``/board/limit-up-log*`` 展示：

- :func:`log_dates`：有日志的交易日（降序，带触板/炸板行数），供前端下拉；
- :func:`log_rows`：某个交易日的日志行；默认**按股票合并**（同一票的
  ``first_touch`` + ``first_break`` 只出一行，炸板信息落在 ``break_*`` 字段），
  ``collapse=False`` 时返回原始事件行（每票最多两行）；
- :func:`log_features`：单行 249 参数（按需展开时才取）。

**名称中带 ST 的行一律不返回**（2026-12-10 起）：表本身是审计日志、库里保留原始事件，
只在读侧过滤；日期列表的计数、当日 summary、``/features`` 明细同口径。

纯读：库/表不存在或读失败均返回空结果，不阻断页面。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

from . import sources
from .exclusions import classify_name

logger = logging.getLogger(__name__)

TABLE = "limit_up_first_log"

#: 读取侧排除「名称中带 ST」的行：表是审计日志，库内保留原始事件，但页面/API 不展示
#: （与看板排除口径一致，2026-12-10 起；见 ``docs/design/board/board-limit-up-log-page.md``）。
_ST_SQL = "COALESCE(name, '') NOT LIKE '%ST%'"


def _is_st_name(name: Any) -> bool:
    """名称是否带 ST（与 ``board.exclusions.classify_name`` 同口径）。"""
    return classify_name(name) == "st"


#: 列表接口返回的列（显式列出，避免 249 参数文本混进列表响应）。
_LIST_COLUMNS = (
    "trade_date",
    "ts_code",
    "event_type",
    "name",
    "tick_time",
    "tick_ns",
    "price",
    "upper_limit",
    "pre_close",
    "pct_chg",
    "model_id",
    "model_version",
    "seal_prob",
    "feature_ts_event_ns",
    "feature_count",
    "feature_missing",
    "created_at",
)


def _connect() -> sqlite3.Connection | None:
    """打开只读库连接；库文件不存在返回 None（页面显示空，不报错）。"""
    from pathlib import Path

    path = sources.immutable_db_path()
    if not Path(path).exists():
        return None
    try:
        return sqlite3.connect(path, timeout=30)
    except sqlite3.Error as exc:
        logger.warning("first_log: 打开库失败 %s: %s", path, exc)
        return None


def log_dates(limit: int = 60) -> list[dict[str, Any]]:
    """有首次事件日志的最近 ``limit`` 个交易日（降序，带触板/炸板行数）。"""
    conn = _connect()
    if conn is None:
        return []
    sql = (
        "SELECT trade_date, COUNT(*) AS rows, "
        " SUM(CASE WHEN event_type = 'first_touch' THEN 1 ELSE 0 END) AS first_touch, "
        " SUM(CASE WHEN event_type = 'first_break' THEN 1 ELSE 0 END) AS first_break "
        f"FROM {TABLE} WHERE {_ST_SQL} "
        "GROUP BY trade_date ORDER BY trade_date DESC LIMIT ?"
    )
    try:
        return [
            {
                "trade_date": str(row[0]),
                "rows": int(row[1] or 0),
                "first_touch": int(row[2] or 0),
                "first_break": int(row[3] or 0),
            }
            for row in conn.execute(sql, (max(1, int(limit)),))
        ]
    except sqlite3.Error as exc:
        logger.warning("first_log: 读取可用交易日失败: %s", exc)
        return []
    finally:
        conn.close()


def log_rows(
    trade_date: str,
    collapse: bool = True,
    min_seal_prob: float | None = None,
) -> dict[str, Any]:
    """某交易日的首次事件日志（按事件时间升序；不含 249 参数明细）。

    ``collapse=True``（默认）：同一 ``ts_code`` 只返回一行，保留**最早**的事件
    （正常就是 ``first_touch``），并把同一票的 ``first_break`` 合并成 ``break_*``
    字段，避免列表里同一只股票出现两次；``collapse=False`` 返回原始事件行。

    ``min_seal_prob``（0~1）：只保留 ``seal_prob >= 阈值`` 的行；``None`` = 不过滤。
    阈值过滤在合并之后执行（按保留行的 ``seal_prob``），缺失封板概率的行会被滤掉。

    **名称带 ST 的行不返回**（审计表里仍保留，只是不展示），其行数记在
    ``summary.excluded_st``。

    返回 ``{date, rows, summary}``。``summary`` 同时保留原始事件计数
    （``first_touch`` / ``first_break``）与合并/过滤信息
    （``raw_rows`` / ``merged`` / ``filtered_out`` / ``excluded_st`` / ``min_seal_prob``）。
    """
    payload: dict[str, Any] = {
        "date": trade_date,
        "rows": [],
        "summary": {
            "rows": 0,
            "raw_rows": 0,
            "first_touch": 0,
            "first_break": 0,
            "merged": 0,
            "filtered_out": 0,
            "excluded_st": 0,
            "min_seal_prob": min_seal_prob,
        },
    }
    if not trade_date:
        return payload
    conn = _connect()
    if conn is None:
        return payload
    columns = ", ".join(_LIST_COLUMNS)
    sql = (
        f"SELECT {columns} FROM {TABLE} WHERE trade_date = ? "
        "ORDER BY tick_time ASC, event_type ASC, ts_code ASC"
    )
    try:
        cur = conn.execute(sql, (trade_date,))
        names = [item[0] for item in cur.description]
        raw_rows = [dict(zip(names, row)) for row in cur.fetchall()]
    except sqlite3.Error as exc:
        logger.warning("first_log: 读取 %s 日志失败: %s", trade_date, exc)
        return payload
    finally:
        conn.close()
    kept_rows = [row for row in raw_rows if not _is_st_name(row.get("name"))]
    excluded_st = len(raw_rows) - len(kept_rows)
    raw_rows = kept_rows
    summary = {
        "rows": len(raw_rows),
        "raw_rows": len(raw_rows),
        "first_touch": 0,
        "first_break": 0,
        "merged": 0,
        "filtered_out": 0,
        "excluded_st": excluded_st,
        "min_seal_prob": min_seal_prob,
    }
    for row in raw_rows:
        event_type = row.get("event_type")
        if event_type in summary:
            summary[event_type] += 1
    if collapse:
        rows = _collapse_by_stock(raw_rows)
        summary["merged"] = len(raw_rows) - len(rows)
    else:
        rows = raw_rows
    if min_seal_prob is not None:
        kept = [
            row for row in rows
            if row.get("seal_prob") is not None and float(row["seal_prob"]) >= min_seal_prob
        ]
        summary["filtered_out"] = len(rows) - len(kept)
        rows = kept
    summary["rows"] = len(rows)
    payload["rows"] = rows
    payload["summary"] = summary
    return payload


def _collapse_by_stock(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """同一 ``ts_code`` 只保留最早一行，并把其它事件合并成附加字段。

    输入已按 ``tick_time`` 升序。当前表最多两类事件，合并字段为：
    - ``break_tick_time`` / ``break_price`` / ``break_pct_chg``：首次炸板信息。
    """
    collapsed: dict[str, dict[str, Any]] = {}
    for row in rows:
        ts_code = str(row.get("ts_code") or "")
        if not ts_code:
            continue
        primary = collapsed.get(ts_code)
        if primary is None:
            item = dict(row)
            item.setdefault("break_tick_time", None)
            item.setdefault("break_price", None)
            item.setdefault("break_pct_chg", None)
            collapsed[ts_code] = item
            continue
        if row.get("event_type") == "first_break" and primary.get("break_tick_time") is None:
            primary["break_tick_time"] = row.get("tick_time")
            primary["break_price"] = row.get("price")
            primary["break_pct_chg"] = row.get("pct_chg")
    return list(collapsed.values())


def log_features(
    trade_date: str, ts_code: str, event_type: str
) -> dict[str, Any] | None:
    """单行 249 参数明细；行不存在/参数缺失/JSON 非法均返回 None。

    返回 ``{date, ts_code, event_type, feature_count, feature_missing, features}``，
    ``features`` 为 ``{signal.field: value}``（JSON 顺序 = 模型输入顺序）。
    """
    if not (trade_date and ts_code and event_type):
        return None
    conn = _connect()
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT feature_count, feature_missing, features_text, name "
            f"FROM {TABLE} WHERE trade_date = ? AND ts_code = ? AND event_type = ?",
            (trade_date, ts_code, event_type),
        ).fetchone()
    except sqlite3.Error as exc:
        logger.warning("first_log: 读取 %s %s %s 参数失败: %s", trade_date, ts_code, event_type, exc)
        return None
    finally:
        conn.close()
    if row is None:
        return None
    if _is_st_name(row[3]):
        return None  # 名称带 ST：列表不展示，明细同样按不存在处理
    try:
        features = json.loads(row[2]) if row[2] else None
    except (TypeError, ValueError):
        features = None
    if not isinstance(features, dict):
        features = None
    return {
        "date": trade_date,
        "ts_code": ts_code,
        "event_type": event_type,
        "feature_count": int(row[0] or 0),
        "feature_missing": int(row[1] or 0),
        "features": features,
    }
