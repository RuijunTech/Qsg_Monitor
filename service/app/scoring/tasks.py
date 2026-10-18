"""创建升级/回滚任务（P2-08）。

任务创建只做**控制面**动作：解析上传会话、校验因子集合与 release 引用、
落 `workflow_tasks` + 12 个步骤计划，并把上传会话写进 `task_logs`
（`event_type=task.uploads`），供步骤执行器后续读取。真正的构件校验/构建在
`validate_factor` / `build_release` 步骤里做（P1-05 执行器）。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping, Optional

from . import aliases, layout, releases, uploads, workflow
from .contracts import FACTOR_NAMES

UPLOADS_EVENT = "task.uploads"


class TaskRequestError(ValueError):
    """任务参数非法。"""


class SessionNotFound(TaskRequestError):
    """上传会话不存在。"""


@dataclass
class CreateTaskResult:
    task_id: str
    operation: str
    base_release_id: Optional[str]
    target_release_id: Optional[str]
    steps: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "operation": self.operation,
            "base_release_id": self.base_release_id,
            "target_release_id": self.target_release_id,
            "steps": self.steps,
        }


def _session(conn: sqlite3.Connection, session_id: Optional[str]) -> Optional[sqlite3.Row]:
    if session_id is None:
        return None
    try:
        return uploads.get_session(conn, session_id)
    except uploads.UploadError as exc:
        raise SessionNotFound(str(exc)) from exc


def resolve_session_factor_uploads(
    conn: sqlite3.Connection, session_id: str
) -> dict[str, Path]:
    """把会话里的 `.so` 按别名映射成因子名（只返回本次上传的文件）。

    不要求一次上传完整 8 个；同一文件名重传会在会话目录内覆盖旧文件。
    """
    _session(conn, session_id)
    aliases.ensure_initial_aliases(conn)
    files: dict[str, Path] = {}
    for path in uploads.list_session_files(session_id, uploads.KIND_FACTOR):
        try:
            alias = aliases.resolve_alias(conn, path.name)
        except aliases.UnknownUploadFile as exc:
            raise TaskRequestError(str(exc)) from exc
        if alias.factor_name in files:
            raise TaskRequestError(f"因子 {alias.factor_name} 对应多个上传文件")
        files[alias.factor_name] = path
    return files


def resolve_session_factors(conn: sqlite3.Connection, session_id: str) -> dict[str, Path]:
    """兼容旧调用：返回本次上传的因子文件（不再强制 8 个）。"""
    return resolve_session_factor_uploads(conn, session_id)


def _baseline_factor_files(
    conn: sqlite3.Connection, base_release_id: Optional[str]
) -> dict[str, Path]:
    """读取当前正式 release 的完整因子文件，作为增量上传的基线。"""
    if not base_release_id:
        return {}
    row = conn.execute(
        "SELECT factor_release_id FROM releases WHERE release_id = ?",
        (base_release_id,),
    ).fetchone()
    if row is None or not row["factor_release_id"]:
        return {}
    factor_id = row["factor_release_id"]
    directory = layout.release_dir("factor", factor_id)
    manifest_path = directory / releases.FACTOR_MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise TaskRequestError(f"基线因子 release 缺少 manifest：{factor_id}")
    try:
        manifest = releases.load_factor_manifest(manifest_path)
    except (releases.ManifestError, OSError) as exc:
        raise TaskRequestError(f"无法读取基线因子 release {factor_id}：{exc}") from exc
    files = {entry.name: directory / entry.file for entry in manifest.factors}
    missing = [name for name in FACTOR_NAMES if name not in files]
    if missing:
        raise TaskRequestError(
            f"基线因子 release 不完整，缺少：{', '.join(missing)}"
        )
    return files


def merge_factor_files(
    conn: sqlite3.Connection,
    base_release_id: Optional[str],
    uploaded: Mapping[str, Path],
) -> dict[str, Path]:
    """基线 8 个因子 + 本次上传；同名因子以本次上传为准。"""
    merged = dict(uploaded)
    missing = [name for name in FACTOR_NAMES if name not in merged]
    if missing:
        baseline = _baseline_factor_files(conn, base_release_id)
        merged = {**baseline, **uploaded}
        missing = [name for name in FACTOR_NAMES if name not in merged]
        if not baseline:
            raise TaskRequestError(
                "上传会话缺少因子文件："
                f"{', '.join(missing)}；当前没有正式版本基线，"
                "首次替换必须一次上传完整 8 个 .so"
            )
    if missing:
        raise TaskRequestError(f"上传会话缺少因子文件：{', '.join(missing)}")
    extra = [name for name in merged if name not in FACTOR_NAMES]
    if extra:
        raise TaskRequestError(f"上传因子不在契约内：{', '.join(extra)}")
    return {name: merged[name] for name in FACTOR_NAMES}


def resolve_session_score(session_id: str) -> Path:
    paths = uploads.list_session_files(session_id, uploads.KIND_SCORE)
    if not paths:
        raise TaskRequestError("上传会话缺少 `.pyz` 打分构件")
    if len(paths) > 1:
        raise TaskRequestError("上传会话有多个 `.pyz`，无法确定使用哪个")
    return paths[0]


def record_uploads(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    factor_session_id: Optional[str],
    score_session_id: Optional[str],
    factor_files: dict[str, Path],
    score_file: Optional[Path],
    uploaded_factor_files: Optional[dict[str, Path]] = None,
) -> None:
    workflow.append_log(
        conn,
        task_id,
        level="INFO",
        event_type=UPLOADS_EVENT,
        message="登记上传会话",
        details={
            "factor_session_id": factor_session_id,
            "score_session_id": score_session_id,
            "factor_files": {name: p.name for name, p in factor_files.items()},
            "uploaded_factor_files": {
                name: p.name for name, p in (uploaded_factor_files or {}).items()
            },
            "score_file": score_file.name if score_file else None,
        },
    )


def get_task_uploads(conn: sqlite3.Connection, task_id: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT details_json FROM task_logs WHERE task_id = ? AND event_type = ? "
        "ORDER BY log_id DESC LIMIT 1",
        (task_id, UPLOADS_EVENT),
    ).fetchone()
    if row is None or not row["details_json"]:
        return None
    return json.loads(row["details_json"])


def task_steps(conn: sqlite3.Connection, task_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT step_name, step_order, status FROM workflow_steps "
        "WHERE task_id = ? ORDER BY step_order",
        (task_id,),
    ).fetchall()
    return [
        {"step_name": r["step_name"], "step_order": r["step_order"], "status": r["status"]}
        for r in rows
    ]


def create_upgrade_task(
    conn: sqlite3.Connection,
    *,
    operator_id: str,
    factor_session_id: Optional[str] = None,
    score_session_id: Optional[str] = None,
) -> CreateTaskResult:
    """从上传会话创建升级任务；至少换因子或换打分之一。"""
    if factor_session_id is None and score_session_id is None:
        raise TaskRequestError("升级任务至少需要因子或打分上传会话")

    factor_changed = factor_session_id is not None
    score_changed = score_session_id is not None
    uploaded_factor_files: dict[str, Path] = {}
    score_file: Optional[Path] = None
    if factor_changed:
        uploaded_factor_files = resolve_session_factor_uploads(conn, factor_session_id)
        if not uploaded_factor_files:
            raise TaskRequestError("上传会话没有因子 .so 文件")
    if score_changed:
        _session(conn, score_session_id)
        score_file = resolve_session_score(score_session_id)

    state = conn.execute(
        "SELECT actual_release_id FROM runtime_state WHERE singleton_id = 1"
    ).fetchone()
    base_release_id = state["actual_release_id"] if state else None
    factor_files: dict[str, Path] = {}
    if factor_changed:
        factor_files = merge_factor_files(
            conn, base_release_id, uploaded_factor_files
        )

    try:
        task_id = workflow.create_task(
            conn,
            operation="upgrade",
            base_release_id=base_release_id,
            target_release_id=None,
            created_by=operator_id,
            factor_changed=factor_changed,
            score_changed=score_changed,
        )
    except workflow.ConcurrentTaskError:
        raise
    record_uploads(
        conn,
        task_id,
        factor_session_id=factor_session_id,
        score_session_id=score_session_id,
        factor_files=factor_files,
        score_file=score_file,
        uploaded_factor_files=uploaded_factor_files,
    )
    return CreateTaskResult(
        task_id=task_id,
        operation="upgrade",
        base_release_id=base_release_id,
        target_release_id=None,
        steps=task_steps(conn, task_id),
    )


def create_rollback_task(
    conn: sqlite3.Connection,
    *,
    operator_id: str,
    target_release_id: str,
) -> CreateTaskResult:
    """回滚到历史 release（目标必须已登记且不等于当前正式版本）。"""
    if not target_release_id:
        raise TaskRequestError("回滚任务必须指定 target_release_id")
    row = conn.execute(
        "SELECT release_id FROM releases WHERE release_id = ?", (target_release_id,)
    ).fetchone()
    if row is None:
        raise TaskRequestError(f"目标 release 不存在：{target_release_id}")
    state = conn.execute(
        "SELECT actual_release_id FROM runtime_state WHERE singleton_id = 1"
    ).fetchone()
    base_release_id = state["actual_release_id"] if state else None
    if base_release_id == target_release_id:
        raise TaskRequestError("目标 release 就是当前正式版本")

    task_id = workflow.create_task(
        conn,
        operation="rollback",
        base_release_id=base_release_id,
        target_release_id=target_release_id,
        created_by=operator_id,
    )
    return CreateTaskResult(
        task_id=task_id,
        operation="rollback",
        base_release_id=base_release_id,
        target_release_id=target_release_id,
        steps=task_steps(conn, task_id),
    )
