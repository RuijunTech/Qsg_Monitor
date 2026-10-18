"""`/admin/scoring/*` 管理接口（阶段五补全，这里先落上传端点 P2-02）。

依赖 `require_admin`；控制库连接通过 `get_conn` 依赖注入，测试可覆盖。
"""

from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import time
from datetime import datetime, timezone
from typing import Iterator, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status

from ..auth.schemas import TokenPayload
import json

from . import aliases, commands, control_db, runtime_state, tasks, uploads, workflow
from .auth import require_admin
from .schemas import (
    CreateTaskRequest,
    CreateTaskResponse,
    CommandResponse,
    ConfirmResponse,
    FactorAliasInfo,
    ReleaseInfo,
    RetryResponse,
    RollbackRequest,
    RollbackResponse,
    RuntimeStateResponse,
    TaskDetailResponse,
    TaskLogInfo,
    TaskLogListResponse,
    TaskStepInfo,
    ValidationMetricInfo,
    UploadedFileInfo,
    UploadSessionResponse,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin/scoring", tags=["scoring-admin"])


def get_conn() -> Iterator[sqlite3.Connection]:
    """控制库连接（缺失/未初始化时 503，避免把运维问题伪装成 400）。"""
    try:
        conn = control_db.connect()
    except FileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="控制库尚未初始化",
        ) from exc
    try:
        yield conn
    finally:
        conn.close()


@router.post(
    "/uploads",
    response_model=UploadSessionResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_upload(
    factor: Optional[UploadFile] = File(default=None),
    score: Optional[UploadFile] = File(default=None),
    upload_session_id: Optional[str] = Form(default=None),
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> UploadSessionResponse:
    """暂存上传文件（`.so` / `.pyz`），返回会话与文件哈希。

    一次可带一个或两个文件；同一会话可多次上传补齐。只做文件级检查，
    不执行 `.pyz` 代码。
    """
    if factor is None and score is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="至少上传一个文件"
        )

    created = False
    session_id = upload_session_id
    if session_id is None:
        session_id = uploads.create_session(conn, user.user_id)
        created = True
    else:
        try:
            uploads.get_session(conn, session_id)
        except uploads.UploadError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc

    results: list[uploads.UploadResult] = []
    try:
        for kind, file in ((uploads.KIND_FACTOR, factor), (uploads.KIND_SCORE, score)):
            if file is None:
                continue
            if not file.filename:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST, detail="缺少文件名"
                )
            results.append(
                uploads.save_upload(
                    conn,
                    session_id=session_id,
                    kind=kind,
                    filename=file.filename,
                    stream=file.file,
                )
            )
    except uploads.UploadTooLarge as exc:
        _cleanup_failed(conn, session_id, created)
        raise HTTPException(
            status_code=413, detail=str(exc)
        ) from exc
    except uploads.UploadError as exc:
        _cleanup_failed(conn, session_id, created)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc
    finally:
        for file in (factor, score):
            if file is not None:
                file.file.close()

    return UploadSessionResponse(
        upload_session_id=session_id,
        status="STAGING",
        files=[
            UploadedFileInfo(
                kind=r.kind, filename=r.filename, sha256=r.sha256, size=r.size
            )
            for r in results
        ],
    )


def _command_error(exc: Exception) -> HTTPException:
    if isinstance(exc, commands.CommandNotFound):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, commands.CommandConflict):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


@router.post(
    "/tasks/{task_id}/finish-observation", response_model=CommandResponse
)
def finish_observation(
    task_id: str,
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> CommandResponse:
    try:
        result = commands.finish_observation(
            conn, task_id=task_id, actor=user.user_id
        )
    except (commands.CommandNotFound, commands.CommandConflict) as exc:
        raise _command_error(exc) from exc
    return CommandResponse(**result)


@router.post("/tasks/{task_id}/confirm", response_model=ConfirmResponse)
def confirm_task(
    task_id: str,
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> ConfirmResponse:
    try:
        result = commands.confirm(conn, task_id=task_id, actor=user.user_id)
    except (commands.CommandNotFound, commands.CommandConflict) as exc:
        raise _command_error(exc) from exc
    return ConfirmResponse(**result)


@router.post("/tasks/{task_id}/cancel", response_model=CommandResponse)
def cancel_task(
    task_id: str,
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> CommandResponse:
    try:
        result = commands.cancel(conn, task_id=task_id, actor=user.user_id)
    except (commands.CommandNotFound, commands.CommandConflict) as exc:
        raise _command_error(exc) from exc
    return CommandResponse(**result)


@router.post("/tasks/{task_id}/retry", response_model=RetryResponse)
def retry_task(
    task_id: str,
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RetryResponse:
    try:
        result = commands.retry(conn, task_id=task_id, actor=user.user_id)
    except (commands.CommandNotFound, commands.CommandConflict) as exc:
        raise _command_error(exc) from exc
    return RetryResponse(**result)


@router.post(
    "/commands/rollback",
    response_model=RollbackResponse,
    status_code=status.HTTP_201_CREATED,
)
def rollback_command(
    request: RollbackRequest,
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RollbackResponse:
    try:
        result = commands.rollback(
            conn,
            actor=user.user_id,
            target_release_id=request.target_release_id,
            skip_observation=request.skip_observation,
        )
    except (commands.CommandNotFound, commands.CommandConflict, commands.CommandInvalid) as exc:
        raise _command_error(exc) from exc
    return RollbackResponse(**result)


@router.get("/state", response_model=RuntimeStateResponse)
def get_state(
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> RuntimeStateResponse:
    return RuntimeStateResponse(**runtime_state.get_runtime_state(conn).as_dict())


SEGMENT_FRESHNESS_WARN_MS = 10_000


@router.get("/runtime")
def get_runtime(
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> dict:
    """控制面观测：受管进程 + 分数段新鲜度（P5-06）。

    - 进程列表优先取 supervisor `/status`（真实在跑的 pid/心跳）；
      supervisor 不可达时退化为 `runtime_instances` 最近记录，并标记 `stale`。
    - 段新鲜度用段文件 mtime 近似（不扫描整个段，避免页面轮询拖慢控制面）；
      `active_score_segment` 额外给出 `active=True`，供页面高亮。
    """
    from ..runner.score_writer import resolve_score_path
    from ..supervisor.client import SupervisorClient, SupervisorClientError

    state = runtime_state.get_runtime_state(conn).as_dict()
    now = time.time()
    instances = []
    for row in conn.execute(
        "SELECT runtime_id, task_id, release_id, role, process_type, pid, "
        "status, last_heartbeat_at, started_at, stopped_at "
        "FROM runtime_instances ORDER BY started_at DESC LIMIT 50"
    ).fetchall():
        item = dict(row)
        age_ms = None
        heartbeat = item.get("last_heartbeat_at")
        if heartbeat:
            try:
                stamp = datetime.fromisoformat(str(heartbeat).replace("Z", "+00:00"))
                age_ms = max(0, int((now - stamp.timestamp()) * 1000))
            except ValueError:
                age_ms = None
        item["heartbeat_age_ms"] = age_ms
        item["stale"] = item.get("status") == "RUNNING" and (
            age_ms is None or age_ms > 5000
        )
        instances.append(item)
    segments = []
    for row in conn.execute(
        "SELECT segment_id, task_id, release_id, role, shared_memory_name, "
        "start_seq, end_seq, capacity, status, created_at, closed_at "
        "FROM score_segments WHERE status <> 'DELETED' "
        "ORDER BY created_at DESC LIMIT 50"
    ).fetchall():
        item = dict(row)
        path = None
        size = None
        age_ms = None
        try:
            resolved = resolve_score_path(row["shared_memory_name"])
            path = str(resolved)
            stat = resolved.stat()
            size = stat.st_size
            age_ms = max(0, int((now - stat.st_mtime) * 1000))
        except (OSError, ValueError):
            path = None
        active = row["shared_memory_name"] == state.get("active_score_segment")
        candidate = row["shared_memory_name"] == state.get("candidate_score_segment")
        tracked = active or candidate
        # 只有被 `runtime_state` 引用的段还在写：其它段（已轮转/已停链）的 mtime
        # 永远停在最后一次写入，报"新鲜度"只会单调上涨，因此只对引用段给年龄。
        item.update(
            path=path,
            size_bytes=size,
            mtime_age_ms=age_ms if tracked else None,
            active=active,
            candidate=candidate,
            tracked=tracked,
            stale=(age_ms is not None and age_ms > SEGMENT_FRESHNESS_WARN_MS)
            if tracked
            else None,
        )
        segments.append(item)

    supervisor: dict = {"available": False, "error": None, "processes": []}
    if os.getenv("QSG_SUPERVISOR_URL") or os.getenv("QSG_SUPERVISOR_TOKEN"):
        try:
            status = SupervisorClient(timeout=2.0).health()
            supervisor = {
                "available": True,
                "error": None,
                "processes": status.get("processes") or [],
            }
        except (SupervisorClientError, ValueError, OSError) as exc:
            supervisor = {"available": False, "error": str(exc), "processes": []}

    return {
        "generated_at": datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z"),
        "state": state,
        "instances": instances,
        "segments": segments,
        "supervisor": supervisor,
    }


@router.get("/releases", response_model=list[ReleaseInfo])
def list_releases(
    limit: int = 50,
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[ReleaseInfo]:
    if limit < 1 or limit > 500:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="limit 必须在 1..500"
        )
    rows = conn.execute(
        "SELECT * FROM releases ORDER BY created_at DESC LIMIT ?", (limit,)
    ).fetchall()
    return [ReleaseInfo(**{key: row[key] for key in row.keys()}) for row in rows]


@router.get("/tasks/{task_id}", response_model=TaskDetailResponse)
def get_task_detail(
    task_id: str,
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> TaskDetailResponse:
    try:
        task = workflow.get_task(conn, task_id)
    except workflow.TaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    steps = [
        TaskStepInfo(
            step_name=row["step_name"], step_order=row["step_order"], status=row["status"]
        )
        for row in workflow.get_steps(conn, task_id)
    ]
    logs = []
    for row in conn.execute(
        "SELECT * FROM task_logs WHERE task_id = ? ORDER BY log_id DESC LIMIT 100",
        (task_id,),
    ).fetchall():
        details = json.loads(row["details_json"]) if row["details_json"] else None
        logs.append(
            TaskLogInfo(
                log_id=row["log_id"],
                level=row["level"],
                event_type=row["event_type"],
                message=row["message"],
                step_id=row["step_id"],
                details=details,
                created_at=row["created_at"],
            )
        )
    return TaskDetailResponse(
        task_id=task["task_id"],
        operation=task["operation"],
        status=task["status"],
        current_step=task["current_step"],
        base_release_id=task["base_release_id"],
        target_release_id=task["target_release_id"],
        created_by=task["created_by"],
        created_at=task["created_at"],
        updated_at=task["updated_at"],
        steps=steps,
        logs=list(reversed(logs)),
    )


@router.get("/tasks/{task_id}/logs", response_model=TaskLogListResponse)
def list_task_logs(
    task_id: str,
    limit: int = 50,
    offset: int = 0,
    level: Optional[str] = None,
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> TaskLogListResponse:
    if limit < 1 or limit > 200:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="limit 必须在 1..200"
        )
    if offset < 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="offset 不能为负"
        )
    try:
        workflow.get_task(conn, task_id)
    except workflow.TaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    where = "task_id = ?"
    params: list = [task_id]
    if level:
        normalized = level.upper()
        if normalized not in {"DEBUG", "INFO", "WARN", "ERROR"}:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="level 必须是 DEBUG/INFO/WARN/ERROR",
            )
        where += " AND level = ?"
        params.append(normalized)
    total = conn.execute(
        f"SELECT COUNT(*) AS n FROM task_logs WHERE {where}", params
    ).fetchone()["n"]
    rows = conn.execute(
        f"SELECT * FROM task_logs WHERE {where} ORDER BY log_id DESC LIMIT ? OFFSET ?",
        [*params, limit, offset],
    ).fetchall()
    items = []
    for row in reversed(rows):
        details = json.loads(row["details_json"]) if row["details_json"] else None
        items.append(
            TaskLogInfo(
                log_id=row["log_id"],
                level=row["level"],
                event_type=row["event_type"],
                message=row["message"],
                step_id=row["step_id"],
                details=details,
                created_at=row["created_at"],
            )
        )
    return TaskLogListResponse(items=items, total=total, limit=limit, offset=offset)


@router.get(
    "/tasks/{task_id}/validation", response_model=list[ValidationMetricInfo]
)
def get_task_validation(
    task_id: str,
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[ValidationMetricInfo]:
    try:
        workflow.get_task(conn, task_id)
    except workflow.TaskNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    rows = conn.execute(
        "SELECT * FROM validation_results WHERE task_id = ? ORDER BY validation_id",
        (task_id,),
    ).fetchall()
    return [
        ValidationMetricInfo(
            metric_name=row["metric_name"],
            actual_value=row["actual_value"],
            threshold_value=row["threshold_value"],
            status=row["status"],
            observed_at=row["observed_at"],
        )
        for row in rows
    ]


@router.get("/aliases", response_model=list[FactorAliasInfo])
def list_aliases(
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> list[FactorAliasInfo]:
    return [
        FactorAliasInfo(
            filename=a.filename,
            factor_name=a.factor_name,
            architecture=a.architecture,
            abi_version=a.abi_version,
            enabled=a.enabled,
            updated_at=a.updated_at,
        )
        for a in aliases.list_aliases(conn)
    ]


@router.post(
    "/tasks",
    response_model=CreateTaskResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_task(
    request: CreateTaskRequest,
    user: TokenPayload = Depends(require_admin),
    conn: sqlite3.Connection = Depends(get_conn),
) -> CreateTaskResponse:
    """创建升级/回滚任务（只落控制面，不启动任何进程）。"""
    try:
        if request.operation == "upgrade":
            result = tasks.create_upgrade_task(
                conn,
                operator_id=user.user_id,
                factor_session_id=request.factor_upload_session_id,
                score_session_id=request.score_upload_session_id,
            )
        elif request.operation == "rollback":
            result = tasks.create_rollback_task(
                conn,
                operator_id=user.user_id,
                target_release_id=request.target_release_id or "",
            )
        else:
            raise tasks.TaskRequestError(
                f"未知 operation：{request.operation!r}（upgrade | rollback）"
            )
    except tasks.SessionNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except workflow.ConcurrentTaskError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (tasks.TaskRequestError, workflow.WorkflowError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)
        ) from exc
    return CreateTaskResponse(
        task_id=result.task_id,
        operation=result.operation,
        base_release_id=result.base_release_id,
        target_release_id=result.target_release_id,
        steps=[TaskStepInfo(**step) for step in result.steps],
    )


def _cleanup_failed(conn: sqlite3.Connection, session_id: str, created: bool) -> None:
    """本次请求新建的会话失败后整体清理；复用的会话保留已成功文件。"""
    if not created:
        return
    try:
        conn.execute(
            "DELETE FROM upload_sessions WHERE upload_session_id = ?", (session_id,)
        )
        conn.commit()
    except sqlite3.Error:  # pragma: no cover - 清理失败不影响错误语义
        logger.warning("清理上传会话失败：%s", session_id, exc_info=True)
    shutil.rmtree(uploads.session_dir(session_id), ignore_errors=True)
