"""上传暂存与文件级检查（设计 §4.2 上传阶段）。

上传阶段**只做文件级检查**（大小、扩展名、zip 结构、SHA-256），绝不执行 `.pyz`
里的代码——重型入口/模型校验在 `validate_score` 步骤由 supervisor 起一次性子进程
完成（决策 D7）。

暂存目录：`<runtime_dir>/staging/<upload_session_id>/<kind>/<filename>`；
同名重传覆盖暂存文件（release 目录不可覆盖，那是 P2-06 的职责）。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Optional

from .control_db import runtime_dir, transaction

KIND_FACTOR = "factor"
KIND_SCORE = "score"
KINDS = (KIND_FACTOR, KIND_SCORE)

_CHUNK = 1024 * 1024
DEFAULT_MAX_UPLOAD_BYTES = 200 * 1024 * 1024

UPLOAD_MANIFEST = "upload-manifest.json"


class UploadError(ValueError):
    """上传失败（`code` 用于映射 HTTP 状态码）。"""

    code = "upload_error"


class UploadTooLarge(UploadError):
    code = "too_large"


class UploadInvalid(UploadError):
    code = "invalid_file"


@dataclass(frozen=True)
class UploadResult:
    kind: str
    filename: str
    path: Path
    sha256: str
    size: int


def max_upload_bytes() -> int:
    raw = os.getenv("QSG_SCORING_MAX_UPLOAD_BYTES", "").strip()
    if not raw:
        return DEFAULT_MAX_UPLOAD_BYTES
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_MAX_UPLOAD_BYTES
    return value if value > 0 else DEFAULT_MAX_UPLOAD_BYTES


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def session_dir(session_id: str) -> Path:
    return runtime_dir() / "staging" / session_id


def create_session(conn: sqlite3.Connection, operator_id: str) -> str:
    """新建上传会话（`upload_sessions` 一行），返回 `upload_session_id`。"""
    if not operator_id.strip():
        raise UploadError("operator_id 不能为空")
    session_id = str(uuid.uuid4())
    now = _now()
    with transaction(conn):
        conn.execute(
            """INSERT INTO upload_sessions
               (upload_session_id, operator_id, status, created_at, updated_at)
               VALUES (?, ?, 'STAGING', ?, ?)""",
            (session_id, operator_id, now, now),
        )
    session_dir(session_id).mkdir(parents=True, exist_ok=True)
    return session_id


def get_session(conn: sqlite3.Connection, session_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM upload_sessions WHERE upload_session_id = ?", (session_id,)
    ).fetchone()
    if row is None:
        raise UploadError(f"上传会话不存在：{session_id}")
    return row


def _validate_name(kind: str, filename: str) -> None:
    if kind not in KINDS:
        raise UploadInvalid(f"未知上传类型：{kind!r}")
    if not filename or filename.strip() != filename:
        raise UploadInvalid("文件名不能为空或含首尾空白")
    if "/" in filename or "\\" in filename or filename in (".", ".."):
        raise UploadInvalid(f"文件名必须是单层文件名：{filename!r}")
    expected = ".so" if kind == KIND_FACTOR else ".pyz"
    if not filename.endswith(expected):
        raise UploadInvalid(f"{kind} 文件必须以 {expected} 结尾：{filename!r}")


def _validate_pyz_structure(path: Path) -> None:
    """zip 结构合法、无路径穿越、含 `__main__.py`（不执行任何代码）。"""
    try:
        with zipfile.ZipFile(path) as zf:
            names = zf.namelist()
    except (zipfile.BadZipFile, OSError) as exc:
        raise UploadInvalid(f"不是合法 zip：{exc}") from exc
    if not names:
        raise UploadInvalid("zip 内容为空")
    for name in names:
        if name.startswith(("/", "\\")) or ".." in name.split("/"):
            raise UploadInvalid(f"zip 包含非法路径：{name!r}")
    if "__main__.py" not in names:
        raise UploadInvalid("`.pyz` 缺少 __main__.py（不是可执行 zipapp）")


def save_upload(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    kind: str,
    filename: str,
    stream: BinaryIO,
    max_bytes: Optional[int] = None,
) -> UploadResult:
    """流式落盘 + SHA-256 + 文件级检查，成功后更新 `upload_sessions`。"""
    get_session(conn, session_id)
    _validate_name(kind, filename)
    limit = max_bytes if max_bytes is not None else max_upload_bytes()

    target_dir = session_dir(session_id) / kind
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / filename
    partial = target.with_suffix(target.suffix + ".part")

    digest = hashlib.sha256()
    size = 0
    try:
        with open(partial, "wb") as fh:
            while True:
                chunk = stream.read(_CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > limit:
                    raise UploadTooLarge(f"文件超过上限 {limit} 字节")
                digest.update(chunk)
                fh.write(chunk)
        if size == 0:
            raise UploadInvalid("文件为空")
        if kind == KIND_SCORE:
            _validate_pyz_structure(partial)
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise

    sha = digest.hexdigest()
    column_prefix = "factor" if kind == KIND_FACTOR else "score"
    now = _now()
    with transaction(conn):
        conn.execute(
            f"""UPDATE upload_sessions
                SET {column_prefix}_file_path = ?, {column_prefix}_sha256 = ?,
                    updated_at = ?
                WHERE upload_session_id = ?""",
            (str(target), sha, now, session_id),
        )
    _update_manifest(session_id, kind, filename, sha, size)
    return UploadResult(kind=kind, filename=filename, path=target, sha256=sha, size=size)


def list_session_files(session_id: str, kind: str) -> list[Path]:
    """列出会话内某类已上传文件（单层，忽略 `.part`）。"""
    if kind not in KINDS:
        raise UploadInvalid(f"未知上传类型：{kind!r}")
    suffix = ".so" if kind == KIND_FACTOR else ".pyz"
    directory = session_dir(session_id) / kind
    if not directory.is_dir():
        return []
    return sorted(p for p in directory.iterdir() if p.is_file() and p.suffix == suffix)


def _update_manifest(
    session_id: str, kind: str, filename: str, sha256: str, size: int
) -> None:
    manifest_path = session_dir(session_id) / UPLOAD_MANIFEST
    data: dict = {}
    if manifest_path.exists():
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            data = {}
    data.setdefault("upload_session_id", session_id)
    entry = {
        "filename": filename,
        "sha256": sha256,
        "size": size,
        "uploaded_at": _now(),
    }
    data.setdefault("files", {})[kind] = entry
    if kind == KIND_FACTOR:
        # `files.factor` 只留最后一个；同名覆盖，完整增量集合放这里
        data.setdefault("factor_files", {})[filename] = entry
    manifest_path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
