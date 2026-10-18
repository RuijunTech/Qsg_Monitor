"""控制数据库：连接、迁移、单例状态初始化。

设计 §10 要求使用**独立** SQLite 控制库（不与 `immutable.db` / `events.db` 混用），
并启用 WAL。SQLite 中的 `runtime_state` 是控制状态唯一权威来源（§12.3），
因此所有写操作都应走 :func:`transaction` 以保证「状态 + 步骤 + 日志」原子提交。

路径可用环境变量覆盖：

- ``QSG_SCORING_CONTROL_DB``：控制库文件路径；
- ``QSG_SCORING_RUNTIME_DIR``：`runtime/` 根目录（staging/releases/...）。
"""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

DEFAULT_CONTROL_DB_PATH = "/nas/qsg_monitor/state/scoring_control.db"
DEFAULT_RUNTIME_DIR = "/nas/qsg_monitor/runtime"

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

# 设计 §10 的 12 张业务表 + 迁移记录表。
EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "schema_migrations",
        "upload_sessions",
        "releases",
        "workflow_tasks",
        "workflow_steps",
        "workflow_step_attempts",
        "task_logs",
        "validation_results",
        "runtime_state",
        "runtime_instances",
        "score_segments",
        "score_consumer_state",
        "factor_file_aliases",
    }
)

_VERSION_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


def control_db_path() -> Path:
    """控制库路径（env 覆盖优先，测试用 tmp_path 覆盖）。"""
    return Path(os.getenv("QSG_SCORING_CONTROL_DB", DEFAULT_CONTROL_DB_PATH))


def runtime_dir() -> Path:
    """`runtime/` 根目录（staging/releases/artifacts/expanded/logs 的父目录）。"""
    return Path(os.getenv("QSG_SCORING_RUNTIME_DIR", DEFAULT_RUNTIME_DIR))


def _configure(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")


def connect(path: Optional[str | Path] = None) -> sqlite3.Connection:
    """打开控制库（库必须已由 :func:`init_control_db` 初始化）。

    返回的连接已开启 WAL / busy_timeout / foreign_keys，`row_factory` 为 Row。
    """
    db_path = Path(path) if path is not None else control_db_path()
    if not db_path.exists():
        raise FileNotFoundError(f"控制库不存在：{db_path}（先执行 init_control_db）")
    conn = sqlite3.connect(
        str(db_path), timeout=30, isolation_level=None, check_same_thread=False
    )
    _configure(conn)
    return conn


def apply_migrations(conn: sqlite3.Connection) -> list[str]:
    """按文件名顺序应用 `migrations/*.sql`，返回本次新应用的版本列表。

    每个版本在一个事务里执行（脚本自带 BEGIN/COMMIT 由 `executescript` 承载），
    同时写入 `schema_migrations`，因此中途失败不会留下半套表。
    """
    conn.execute(
        """CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )"""
    )
    applied = {row[0] for row in conn.execute("SELECT version FROM schema_migrations")}
    newly_applied: list[str] = []
    for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
        version = sql_file.stem
        if version in applied:
            continue
        if not _VERSION_RE.match(version):
            raise ValueError(f"非法迁移版本名：{version}")
        script = sql_file.read_text(encoding="utf-8")
        conn.executescript(
            "BEGIN;\n"
            + script
            + f"\nINSERT INTO schema_migrations (version) VALUES ('{version}');\nCOMMIT;"
        )
        newly_applied.append(version)
    return newly_applied


def ensure_runtime_state(conn: sqlite3.Connection) -> None:
    """幂等写入单例行（`singleton_id=1`），保留已有状态。"""
    conn.execute("INSERT OR IGNORE INTO runtime_state (singleton_id) VALUES (1)")


def init_control_db(path: Optional[str | Path] = None) -> Path:
    """建目录、应用迁移、写入单例行，返回控制库路径（幂等）。"""
    db_path = Path(path) if path is not None else control_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        str(db_path), timeout=30, isolation_level=None, check_same_thread=False
    )
    try:
        _configure(conn)
        apply_migrations(conn)
        ensure_runtime_state(conn)
    finally:
        conn.close()
    return db_path


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """显式事务（连接以 autocommit 打开，这里统一 BEGIN/COMMIT/ROLLBACK）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def table_names(conn: sqlite3.Connection) -> set[str]:
    """当前库中的表名集合（测试与启动自检用）。"""
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        if not row[0].startswith("sqlite_")
    }
