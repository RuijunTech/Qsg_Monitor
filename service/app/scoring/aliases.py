"""上传文件名 → 规范因子名映射（设计 §4.1、§10.12）。

`.so` 文件名允许任意格式，但后端只认服务端登记过的文件名；未知文件名拒传。
映射表由部署初始化命令（P1-08）注册初始 8 条，之后新增因子/改文件名走管理接口。

映射是**精确匹配**：大小写、后缀、目录层级都必须一致，不做模糊猜测。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from .contracts import FACTOR_NAMES
from .control_db import transaction

DEFAULT_ARCHITECTURE = "x86_64"


class AliasError(ValueError):
    """映射登记/查询错误。"""


class UnknownUploadFile(AliasError):
    """文件名未登记（或已禁用），应拒绝上传。"""

    def __init__(self, filename: str) -> None:
        self.filename = filename
        super().__init__(f"未登记的因子文件名：{filename}")


@dataclass(frozen=True)
class FactorAlias:
    filename: str
    factor_name: str
    architecture: str
    abi_version: int
    enabled: bool
    updated_at: Optional[str] = None


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _validate_filename(filename: str) -> None:
    if not filename or filename.strip() != filename:
        raise AliasError("文件名不能为空或含首尾空白")
    if "/" in filename or "\\" in filename or filename in (".", ".."):
        raise AliasError(f"文件名必须是单层文件名：{filename!r}")
    if not filename.endswith(".so"):
        raise AliasError(f"因子文件名必须是小写 .so 结尾：{filename!r}")


def _row_to_alias(row: sqlite3.Row) -> FactorAlias:
    return FactorAlias(
        filename=row["filename"],
        factor_name=row["factor_name"],
        architecture=row["architecture"],
        abi_version=row["abi_version"],
        enabled=bool(row["enabled"]),
        updated_at=row["updated_at"],
    )


def register_alias(
    conn: sqlite3.Connection,
    *,
    filename: str,
    factor_name: str,
    architecture: str = DEFAULT_ARCHITECTURE,
    abi_version: int = 1,
    enabled: bool = True,
) -> FactorAlias:
    """登记/更新一条映射（同文件名可重复登记，覆盖旧值）。"""
    _validate_filename(filename)
    if factor_name not in FACTOR_NAMES:
        raise AliasError(f"不是契约内因子：{factor_name!r}")
    if not architecture or not architecture.replace("_", "").isalnum():
        raise AliasError(f"非法架构名：{architecture!r}")
    if not isinstance(abi_version, int) or abi_version < 1:
        raise AliasError(f"abi_version 必须是 >=1 的整数：{abi_version!r}")

    now = _now()
    try:
        with transaction(conn):
            conn.execute(
                """INSERT INTO factor_file_aliases
                   (filename, factor_name, architecture, abi_version, enabled, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT (filename) DO UPDATE SET
                     factor_name = excluded.factor_name,
                     architecture = excluded.architecture,
                     abi_version = excluded.abi_version,
                     enabled = excluded.enabled,
                     updated_at = excluded.updated_at""",
                (filename, factor_name, architecture, abi_version, int(enabled), now),
            )
    except sqlite3.IntegrityError as exc:  # factor_name UNIQUE
        raise AliasError(
            f"因子 {factor_name!r} 已绑定到其他文件名（一个因子只能有一个文件）"
        ) from exc
    alias = get_alias(conn, filename)
    assert alias is not None
    return alias


def get_alias(conn: sqlite3.Connection, filename: str) -> Optional[FactorAlias]:
    row = conn.execute(
        "SELECT * FROM factor_file_aliases WHERE filename = ?", (filename,)
    ).fetchone()
    return _row_to_alias(row) if row else None


def resolve_alias(conn: sqlite3.Connection, filename: str) -> FactorAlias:
    """上传时识别文件名；未登记或已禁用都拒绝。"""
    alias = get_alias(conn, filename)
    if alias is None or not alias.enabled:
        raise UnknownUploadFile(filename)
    return alias


def ensure_initial_aliases(conn: sqlite3.Connection) -> int:
    """补齐缺失的初始 8 条映射，返回新增条数（不覆盖已自定义的映射）。"""
    added = 0
    for entry in initial_aliases():
        if get_alias(conn, entry["filename"]) is None:
            register_alias(conn, **entry)
            added += 1
    return added


def list_aliases(
    conn: sqlite3.Connection, *, enabled_only: bool = False
) -> list[FactorAlias]:
    sql = "SELECT * FROM factor_file_aliases"
    if enabled_only:
        sql += " WHERE enabled = 1"
    sql += " ORDER BY factor_name"
    return [_row_to_alias(row) for row in conn.execute(sql)]


def set_alias_enabled(conn: sqlite3.Connection, filename: str, enabled: bool) -> FactorAlias:
    alias = get_alias(conn, filename)
    if alias is None:
        raise UnknownUploadFile(filename)
    with transaction(conn):
        conn.execute(
            "UPDATE factor_file_aliases SET enabled = ?, updated_at = ? WHERE filename = ?",
            (int(enabled), _now(), filename),
        )
    updated = get_alias(conn, filename)
    assert updated is not None
    return updated


def delete_alias(conn: sqlite3.Connection, filename: str) -> None:
    with transaction(conn):
        conn.execute("DELETE FROM factor_file_aliases WHERE filename = ?", (filename,))


def initial_aliases() -> list[dict]:
    """初始 8 条映射（部署初始化命令与测试共用）。

    默认文件名取 hlib 构建产物命名 `lib<factor>_signal.so`；生产部署可用
    `register_alias` 改成实际文件名。
    """
    return [
        {
            "filename": f"lib{name}_signal.so",
            "factor_name": name,
            "architecture": DEFAULT_ARCHITECTURE,
            "abi_version": 1,
            "enabled": True,
        }
        for name in FACTOR_NAMES
    ]
