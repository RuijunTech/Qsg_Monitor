"""操作审计与结构化日志（P1-07）。

审计分两处落地，都不新增表（保持设计 §10 的 12 张业务表不变）：

- **有任务的操作**（创建/确认/取消/回滚/上传到任务）：写 `task_logs`，
  `event_type = "audit.<action>"`，`details_json` 里带 `actor` / `target`；
- **无任务的操作**（上传会话、supervisor 停机、部署初始化）：写
  `runtime/audit/audit-YYYY-MM-DD.jsonl`（append-only），并同时进标准日志。

日志上下文（task_id / release_id / actor）通过 ``logging.LoggerAdapter`` 注入，
supervisor 与 Runner 共用同一套 JSON 格式，便于按 task_id 串联。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from . import layout

AUDIT_PREFIX = "audit."
LOG_FORMAT_KEYS = ("ts", "level", "logger", "message", "task_id", "release_id", "actor")

_lock = threading.Lock()


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(
                timespec="milliseconds"
            ),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in ("task_id", "release_id", "actor"):
            value = getattr(record, key, None)
            if value:
                payload[key] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def configure_logging(
    *,
    log_path: Optional[str | Path] = None,
    level: str = "INFO",
    logger_names: tuple[str, ...] = ("qsg",),
) -> None:
    """给 qsg.* 日志装 JSON handler（幂等，重复调用不叠加）。"""
    handler = logging.StreamHandler()
    handler.setFormatter(_JsonFormatter())
    handlers: list[logging.Handler] = [handler]
    if log_path is not None:
        path = Path(log_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(path, encoding="utf-8")
        file_handler.setFormatter(_JsonFormatter())
        handlers.append(file_handler)
    for name in logger_names:
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.handlers = handlers
        logger.propagate = False


def get_logger(name: str, **context: Any) -> logging.LoggerAdapter:
    """带上下文的结构化 logger：``get_logger(__name__, task_id=...)``。"""
    return logging.LoggerAdapter(logging.getLogger(name), context)


def audit_log_path(day: Optional[datetime] = None) -> Path:
    day = day or datetime.now(timezone.utc)
    return layout.audit_dir() / f"audit-{day.strftime('%Y-%m-%d')}.jsonl"


def _append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    with _lock:
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def record_event(
    conn: Optional[sqlite3.Connection],
    *,
    action: str,
    actor: str,
    task_id: Optional[str] = None,
    step_name: Optional[str] = None,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    level: str = "INFO",
    message: Optional[str] = None,
    details: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """记录一条审计事件；返回落盘/落库的 payload（便于调用方断言）。"""
    if not action or not actor:
        raise ValueError("审计事件必须带 action 与 actor")
    payload: dict[str, Any] = {
        "action": action,
        "actor": actor,
        "target_type": target_type,
        "target_id": target_id,
        "task_id": task_id,
        "step": step_name,
        "at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
    }
    if details:
        payload["details"] = details

    logger = get_logger("qsg.audit", task_id=task_id or "", actor=actor)
    log_level = getattr(logging, level.upper(), logging.INFO)
    logger.log(log_level, "audit.%s %s", action, message or "")

    if task_id:
        from .workflow import append_log

        if conn is None:
            raise ValueError("有 task_id 的审计事件必须提供控制库连接")
        append_log(
            conn,
            task_id,
            level=level.upper(),
            event_type=f"{AUDIT_PREFIX}{action}",
            message=message or action,
            step_name=step_name,
            details=payload,
        )
    else:
        _append_jsonl(audit_log_path(), payload)
    return payload


def list_task_events(
    conn: sqlite3.Connection,
    *,
    task_id: Optional[str] = None,
    action: Optional[str] = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """读取任务审计事件（时间正序）。"""
    sql = "SELECT * FROM task_logs WHERE event_type LIKE ?"
    params: list[Any] = [f"{AUDIT_PREFIX}%"]
    if task_id is not None:
        sql += " AND task_id = ?"
        params.append(task_id)
    if action is not None:
        sql += " AND event_type = ?"
        params.append(f"{AUDIT_PREFIX}{action}")
    sql += " ORDER BY log_id DESC LIMIT ?"
    params.append(limit)
    rows = conn.execute(sql, params).fetchall()
    events = []
    for row in reversed(rows):
        details = json.loads(row["details_json"]) if row["details_json"] else {}
        events.append(
            {
                "log_id": row["log_id"],
                "task_id": row["task_id"],
                "step_id": row["step_id"],
                "level": row["level"],
                "event_type": row["event_type"],
                "message": row["message"],
                "created_at": row["created_at"],
                "details": details,
            }
        )
    return events


def read_audit_file(path: str | Path) -> list[dict[str, Any]]:
    file_path = Path(path)
    if not file_path.is_file():
        return []
    events = []
    for line in file_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            events.append(json.loads(line))
    return events
