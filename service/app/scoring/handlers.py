"""12 个步骤的默认 handler（P0 编排接入）。

每个 handler 只做一件事，失败用 :class:`StepFailure` 表达：

- 契约/哈希/配置错误 → `transient=False`（不重试，任务直接 FAILED）；
- 进程未就绪/段未出现 → `transient=True`（执行器按 1/5/15s 退避）。

所有跨进程动作都通过 `SupervisorClient` 转给 supervisor（D6/D10）；本进程
只读控制库与共享内存做判定。
"""

from __future__ import annotations

import math
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping, Optional

from ..persistence.factor_table_reader import FactorTableReader
from ..supervisor import chain_registry, segment_manager
from ..supervisor.client import SupervisorClient, SupervisorClientError
from . import (
    contracts,
    layout,
    pyz,
    release_builder,
    releases,
    tasks,
    validator,
    verification,
    workflow,
)
from .executor import StepCancelled, StepContext, StepFailure
from .score_reader import ScoreReaderError, ScoreSegmentReader

TZ = timezone(timedelta(hours=8))
FACTOR_RELEASE_NS = "qsg-monitor-factor"
SCORE_RELEASE_NS = "qsg-monitor-score"
COMBINED_RELEASE_NS = "qsg-monitor-combined"


def _now() -> datetime:
    return datetime.now(TZ)


def _now_iso() -> str:
    return _now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "+08:00"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


def _trade_date(options: Mapping) -> str:
    explicit = str(options.get("trade_date") or os.getenv("QSG_SCORING_TRADE_DATE", "")).strip()
    return explicit or _now().strftime("%Y%m%d")


def _db_root(options: Mapping) -> str:
    return str(
        options.get("db_root")
        or os.getenv("QUOTE_MDBX_ROOT")
        or "/srv/quote/data"
    )


def _stable_id(namespace: str, task_id: str, kind: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}:{task_id}:{kind}"))


def _task(conn, task_id: str):
    try:
        return workflow.get_task(conn, task_id)
    except workflow.TaskNotFound as exc:
        raise StepFailure(str(exc), transient=False) from exc


def _target_release(conn, task_id: str) -> str:
    task = _task(conn, task_id)
    target = task["target_release_id"]
    if not target:
        raise StepFailure("任务没有目标 release", transient=False)
    return target


def _load_release(conn, release_id: str):
    try:
        return chain_registry._load_release(conn, release_id)
    except chain_registry.ChainSpecError as exc:
        raise StepFailure(str(exc), transient=False) from exc


def _uploads(conn, task_id: str) -> dict:
    data = tasks.get_task_uploads(conn, task_id)
    if not data:
        raise StepFailure("任务缺少上传会话登记（task.uploads）", transient=False)
    return data


def _resolve_uploaded_factor_files(conn, task_id: str) -> dict[str, Path]:
    """只返回本次上传的因子文件（用于校验，不重复校验基线文件）。"""
    data = _uploads(conn, task_id)
    factor_session = data.get("factor_session_id")
    if not factor_session:
        return {}
    try:
        return tasks.resolve_session_factor_uploads(conn, factor_session)
    except tasks.TaskRequestError as exc:
        raise StepFailure(str(exc), transient=False) from exc


def _resolve_upload_files(conn, task_id: str) -> tuple[dict[str, Path], Optional[Path]]:
    """返回构建 release 用的完整因子集合：基线 + 本次上传（同名覆盖）。"""
    data = _uploads(conn, task_id)
    task = _task(conn, task_id)
    factor_files: dict[str, Path] = {}
    factor_session = data.get("factor_session_id")
    if factor_session:
        try:
            uploaded = tasks.resolve_session_factor_uploads(conn, factor_session)
            factor_files = tasks.merge_factor_files(
                conn, task["base_release_id"], uploaded
            )
        except tasks.TaskRequestError as exc:
            raise StepFailure(str(exc), transient=False) from exc
    score_file = None
    score_session = data.get("score_session_id")
    if score_session:
        try:
            score_file = tasks.resolve_session_score(score_session)
        except tasks.TaskRequestError as exc:
            raise StepFailure(str(exc), transient=False) from exc
    return factor_files, score_file


def _ensure_factor_release(conn, task_id: str, files: Mapping[str, Path]):
    release_id = _stable_id(FACTOR_RELEASE_NS, task_id, "factor")
    directory = layout.release_dir("factor", release_id)
    manifest_path = directory / releases.FACTOR_MANIFEST_FILENAME
    if manifest_path.is_file():
        return releases.load_factor_manifest(manifest_path), release_id
    try:
        built = release_builder.build_factor_release(
            files, factor_release_id=release_id
        )
    except release_builder.ReleaseBuildError as exc:
        raise StepFailure(str(exc), transient=False) from exc
    return built.manifest, release_id


def _ensure_score_release(conn, task_id: str, score_file: Path):
    release_id = _stable_id(SCORE_RELEASE_NS, task_id, "score")
    directory = layout.release_dir("score", release_id)
    manifest_path = directory / releases.SCORE_MANIFEST_FILENAME
    if manifest_path.is_file():
        return releases.load_score_manifest(manifest_path), release_id
    try:
        built = release_builder.build_score_release(
            score_file, score_release_id=release_id
        )
    except release_builder.ReleaseBuildError as exc:
        raise StepFailure(str(exc), transient=False) from exc
    return built.manifest, release_id


def _ensure_combined(conn, task_id: str, factor, score):
    release_id = _stable_id(COMBINED_RELEASE_NS, task_id, "combined")
    path = layout.combined_release_dir(release_id) / layout.RELEASE_MANIFEST_NAME
    if path.is_file():
        combined = releases.load_combined_release(path)
        with conn:
            conn.execute(
                """INSERT OR IGNORE INTO releases
                   (release_id, factor_release_id, score_release_id,
                    factor_schema_version, score_input_schema_version,
                    score_output_schema_version, manifest_path, status, created_by)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'READY', ?)""",
                (
                    combined.release_id,
                    combined.factor_release_id,
                    combined.score_release_id,
                    combined.factor_schema_version,
                    combined.score_input_schema_version,
                    combined.score_output_schema_version,
                    str(path),
                    _task(conn, task_id)["created_by"],
                ),
            )
        return combined
    try:
        return release_builder.combine_releases(
            conn,
            factor,
            score,
            created_by="system",
            release_id=release_id,
        )
    except release_builder.ReleaseBuildError as exc:
        raise StepFailure(str(exc), transient=False) from exc


def _update_target(conn, task_id: str, release_id: str) -> None:
    with conn:
        conn.execute(
            "UPDATE workflow_tasks SET target_release_id = ?, updated_at = ? "
            "WHERE task_id = ?",
            (release_id, _now_iso(), task_id),
        )


# ── handlers ────────────────────────────────────────────────────────────────


def prepare_upload(ctx: StepContext) -> dict:
    task = _task(ctx.conn, ctx.task_id)
    if task["operation"] == "rollback":
        target = _target_release(ctx.conn, ctx.task_id)
        factor, score, factor_path, score_dir, _ = _load_release(ctx.conn, target)
        return {
            "operation": "rollback",
            "target_release_id": target,
            "factor_release_id": factor.factor_release_id,
            "score_release_id": score.score_release_id,
        }

    factor_files, score_file = _resolve_upload_files(ctx.conn, ctx.task_id)
    if not factor_files and score_file is None:
        raise StepFailure("升级任务没有可用上传文件", transient=False)
    return {
        "operation": "upgrade",
        "factor_files": {name: str(path) for name, path in factor_files.items()},
        "score_file": str(score_file) if score_file else None,
        "base_release_id": task["base_release_id"],
    }


def validate_factor(ctx: StepContext) -> dict:
    task = _task(ctx.conn, ctx.task_id)
    if task["operation"] == "rollback":
        factor, _score, _fp, _sd, _ = _load_release(
            ctx.conn, _target_release(ctx.conn, ctx.task_id)
        )
        paths = release_builder.release_signal_paths(factor)
    else:
        factor_files = _resolve_uploaded_factor_files(ctx.conn, ctx.task_id)
        paths = list(factor_files.values())

    client = _validation_client(ctx)
    results = []
    for path in paths:
        if client is not None:
            try:
                payload = client.validate_factor(str(path))
            except SupervisorClientError as exc:
                raise StepFailure(
                    str(exc),
                    transient=not (exc.status and 400 <= exc.status < 500),
                    code="validator_unavailable",
                ) from exc
            if not payload.get("ok"):
                raise StepFailure(
                    f"因子校验失败：{path}：{'; '.join(payload.get('errors') or []) or 'unknown'}",
                    transient=False,
                    details={"path": str(path), "errors": payload.get("errors") or []},
                )
            results.append(
                {
                    "path": str(path),
                    "sha256": payload.get("sha256"),
                    "architecture": payload.get("architecture"),
                    "abi_version": payload.get("runtime_abi_version"),
                }
            )
            continue
        try:
            result = validator.require_valid_factor(path)
        except validator.ValidatorUnavailable as exc:
            raise StepFailure(str(exc), transient=False, code="validator_unavailable") from exc
        except validator.ValidatorError as exc:
            raise StepFailure(str(exc), transient=True, code="temporarily_unavailable") from exc
        except validator.FactorValidationFailed as exc:
            raise StepFailure(
                f"因子校验失败：{path}：{'; '.join(exc.result.errors) or 'unknown'}",
                transient=False,
                details={"path": str(path), "errors": list(exc.result.errors)},
            ) from exc
        results.append(
            {
                "path": str(path),
                "sha256": result.sha256,
                "architecture": result.architecture,
                "abi_version": result.runtime_abi_version,
            }
        )
    return {"factors": results}


def validate_score(ctx: StepContext) -> dict:
    task = _task(ctx.conn, ctx.task_id)
    if task["operation"] == "rollback":
        _factor, score, _fp, score_dir, _ = _load_release(
            ctx.conn, _target_release(ctx.conn, ctx.task_id)
        )
        pyz_path = score_dir / score.pyz_file
        digest = score.score_sha256
    else:
        _factor_files, score_file = _resolve_upload_files(ctx.conn, ctx.task_id)
        if score_file is None:
            return {"skipped": True}
        pyz_path = score_file
        digest = release_builder.sha256_file(score_file)

    client = _validation_client(ctx)
    if client is not None:
        try:
            payload = client.validate_score(str(pyz_path), sha256=digest)
        except SupervisorClientError as exc:
            raise StepFailure(
                str(exc),
                transient=not (exc.status and 400 <= exc.status < 500),
                code="temporarily_unavailable",
            ) from exc
        if not payload.get("ok"):
            raise StepFailure(
                "打分构件校验失败：" + ("；".join(payload.get("errors") or []) or "unknown"),
                transient=False,
            )
        return {
            "sha256": digest,
            "expanded_path": payload.get("expanded"),
            "entry": payload.get("entry"),
            "contract": payload.get("contract") or {},
        }

    try:
        expanded = pyz.extract_pyz(pyz_path, digest)
        result = pyz.require_valid_pyz(expanded)
    except pyz.PyzInvalid as exc:
        raise StepFailure(str(exc), transient=False) from exc
    except pyz.PyzError as exc:
        raise StepFailure(str(exc), transient=False) from exc
    return {
        "sha256": digest,
        "expanded_path": str(expanded),
        "entry": result.entry,
        "contract": result.contract or {},
    }


def build_release(ctx: StepContext) -> dict:
    task = _task(ctx.conn, ctx.task_id)
    if task["operation"] == "rollback":
        target = _target_release(ctx.conn, ctx.task_id)
        factor, score, _fp, _sd, _ = _load_release(ctx.conn, target)
        errors = release_builder.verify_release_files(factor, score)
        if errors:
            raise StepFailure("；".join(errors), transient=False)
        return {"release_id": target, "reused": True}

    factor_files, score_file = _resolve_upload_files(ctx.conn, ctx.task_id)
    base_id = task["base_release_id"]
    base_factor = base_score = None
    if base_id:
        base_factor, base_score, _fp, _sd, _ = _load_release(ctx.conn, base_id)

    factor = base_factor
    if factor_files:
        factor, _factor_id = _ensure_factor_release(
            ctx.conn, ctx.task_id, factor_files
        )
    if factor is None:
        raise StepFailure("缺少因子 release（无基线且未上传因子）", transient=False)

    score = base_score
    if score_file is not None:
        score, _score_id = _ensure_score_release(
            ctx.conn, ctx.task_id, score_file
        )
    if score is None:
        raise StepFailure("缺少打分 release（无基线且未上传 .pyz）", transient=False)

    combined = _ensure_combined(ctx.conn, ctx.task_id, factor, score)
    _update_target(ctx.conn, ctx.task_id, combined.release_id)
    return {
        "release_id": combined.release_id,
        "factor_release_id": combined.factor_release_id,
        "score_release_id": combined.score_release_id,
    }


def _validation_client(ctx: StepContext):
    """D7：有 supervisor 时校验命令发过去；单测无 supervisor 时走本地子进程。"""
    injected = ctx.options.get("supervisor_client")
    if injected is not None:
        return injected
    if not os.getenv("QSG_SUPERVISOR_URL"):
        return None
    try:
        return SupervisorClient()
    except SupervisorClientError:
        return None


def _supervisor(ctx: StepContext) -> SupervisorClient:
    injected = ctx.options.get("supervisor_client")
    if injected is not None:
        return injected
    try:
        return SupervisorClient()
    except SupervisorClientError as exc:
        raise StepFailure(str(exc), transient=False) from exc


def _chain_spec(ctx: StepContext, *, release_id: str) -> dict:
    return {
        "task_id": ctx.task_id,
        "role": "candidate",
        "release_id": release_id,
        "date": _trade_date(ctx.options),
        "db_root": _db_root(ctx.options),
        "strategy_id": str(ctx.options.get("strategy_id") or "limit_up_runner"),
    }


def start_candidate_factor(ctx: StepContext) -> dict:
    release_id = _target_release(ctx.conn, ctx.task_id)
    client = _supervisor(ctx)
    try:
        status = client.start_chain(
            _chain_spec(ctx, release_id=release_id),
            timeout=float(ctx.options.get("start_timeout") or 60.0),
        )
    except SupervisorClientError as exc:
        transient = exc.status is None or exc.status >= 500
        raise StepFailure(
            str(exc),
            transient=transient,
            code="supervisor_unavailable" if transient else "step_failed",
        ) from exc
    from . import runtime_state

    runtime_state.set_candidate(
        ctx.conn,
        task_id=ctx.task_id,
        release_id=release_id,
        factor_segment=status.get("factor_segment"),
        score_segment=status.get("score_segment"),
    )
    ctx.log(
        "候选因子进程已启动",
        segment=status.get("factor_segment"),
        runner_segment=status.get("score_segment"),
    )
    return {
        "release_id": release_id,
        "factor_segment": status.get("factor_segment"),
        "score_segment": status.get("score_segment"),
    }


def start_candidate_score(ctx: StepContext) -> dict:
    release_id = _target_release(ctx.conn, ctx.task_id)
    client = _supervisor(ctx)
    try:
        status = client.start_chain(
            _chain_spec(ctx, release_id=release_id),
            timeout=float(ctx.options.get("start_timeout") or 60.0),
        )
    except SupervisorClientError as exc:
        raise StepFailure(
            str(exc), transient=True, code="supervisor_unavailable"
        ) from exc
    runner = status.get("runner") or {}
    if not runner.get("running"):
        raise StepFailure(
            "候选 Runner 未运行", transient=True, code="process_not_ready"
        )
    from . import runtime_state

    runtime_state.set_candidate(
        ctx.conn,
        task_id=ctx.task_id,
        release_id=release_id,
        factor_segment=status.get("factor_segment"),
        score_segment=status.get("score_segment"),
    )
    return {
        "release_id": release_id,
        "factor_segment": status.get("factor_segment"),
        "score_segment": status.get("score_segment"),
        "runner_pid": runner.get("pid"),
    }


def _score_path(segment_name: str) -> Path:
    return segment_manager.shm_dir() / segment_name


def warmup_candidate(ctx: StepContext) -> dict:
    segment = str(ctx.options.get("score_segment") or "")
    if not segment:
        client = _supervisor(ctx)
        try:
            chains = client.list_chains()
        except SupervisorClientError as exc:
            raise StepFailure(
                str(exc), transient=True, code="supervisor_unavailable"
            ) from exc
        match = next(
            (
                c
                for c in chains
                if c.get("task_id") == ctx.task_id and c.get("role") == "candidate"
            ),
            None,
        )
        if match is None:
            raise StepFailure("候选链路未启动", transient=True, code="process_not_ready")
        segment = match.get("score_segment") or ""
    if not segment:
        raise StepFailure("候选分数段未登记", transient=True, code="process_not_ready")

    timeout = float(
        ctx.options.get("warmup_timeout") or _env_float("QSG_SCORING_WARMUP_TIMEOUT", 120.0)
    )
    deadline = time.monotonic() + timeout
    path = _score_path(segment)
    while time.monotonic() < deadline:
        try:
            with ScoreSegmentReader(path) as reader:
                if reader.all_frames():
                    return {"score_segment": segment, "frames": len(reader.all_frames())}
        except (ScoreReaderError, OSError, ValueError):
            pass
        time.sleep(float(ctx.options.get("poll_interval") or 2.0))
    raise StepFailure(
        f"候选在 {timeout:.0f}s 内没有产出分数帧",
        transient=True,
        code="process_not_ready",
        details={"score_segment": segment},
    )


def _latest_step_result(conn, task_id: str, step_name: str) -> Optional[dict]:
    row = conn.execute(
        "SELECT a.result_json FROM workflow_step_attempts a "
        "JOIN workflow_steps s ON s.step_id = a.step_id "
        "WHERE s.task_id = ? AND s.step_name = ? "
        "ORDER BY a.attempt_no DESC LIMIT 1",
        (task_id, step_name),
    ).fetchone()
    if row is None or not row["result_json"]:
        return None
    import json

    try:
        return json.loads(row["result_json"])
    except ValueError:
        return None


def _is_after_hours(options: Mapping) -> bool:
    override = str(options.get("after_hours", "")).strip()
    if override in ("1", "true", "True"):
        return True
    if override in ("0", "false", "False"):
        return False
    now = _now()
    return (now.hour, now.minute) >= (15, 30)


def _frame_invalid(frame) -> bool:
    """`score` 是 0~100 排名分，`seal_prob` 是 0~1 概率。"""
    score = getattr(frame, "score", None)
    seal = getattr(frame, "seal_prob", None)
    if score is None or not math.isfinite(score) or score < 0.0 or score > 100.0:
        return True
    if seal is None or not math.isfinite(seal) or seal < 0.0 or seal > 1.0:
        return True
    return False


def verify_candidate(ctx: StepContext) -> dict:
    started = (
        _latest_step_result(ctx.conn, ctx.task_id, "start_candidate_factor")
        or _latest_step_result(ctx.conn, ctx.task_id, "start_candidate_score")
        or {}
    )
    score_segment = str(started.get("score_segment") or ctx.options.get("score_segment") or "")
    factor_segment = str(
        started.get("factor_segment") or ctx.options.get("factor_segment") or ""
    )
    if not score_segment:
        raise StepFailure("缺少候选分数段名", transient=False)
    path = _score_path(score_segment)
    rounds = int(ctx.options.get("verify_rounds") or _env_int("QSG_SCORING_VERIFY_ROUNDS", 6))
    interval = float(
        ctx.options.get("verify_interval") or _env_float("QSG_SCORING_VERIFY_INTERVAL", 5.0)
    )
    if rounds <= 0:
        raise StepFailure("verify_rounds 必须为正", transient=False)

    sleep = ctx.options.get("sleep") or time.sleep
    observation_started = time.monotonic()
    new_frame_counts: list[int] = []
    verifier = verification.CandidateVerifier()
    factor_reader = None
    if factor_segment:
        try:
            factor_reader = FactorTableReader(factor_segment)
        except Exception:  # noqa: BLE001 - 因子段未就绪时按 0 输入处理
            factor_reader = None
    try:
        with ScoreSegmentReader(path) as reader:
            for index in range(rounds):
                # 槽位布局下 poll() 只返回“本轮变过的 key”，指标必须基于全表快照，
                # 否则 `missing = expected - len(keys)` 会在第二轮起变成全市场缺失。
                poll = reader.poll()
                frames = reader.snapshot()
                new_frames = len(poll.frames)
                expected = 0
                if factor_reader is not None:
                    try:
                        expected = len(factor_reader.read_all())
                    except Exception:  # noqa: BLE001
                        expected = 0
                keys = {(f.trade_date, f.ts_code) for f in frames}
                missing = max(expected - len(keys), 0)
                invalid = sum(1 for f in frames if _frame_invalid(f))
                now_ms = int(time.time() * 1000)
                freshness = max(
                    (
                        now_ms - f.produced_at
                        for f in frames
                        if getattr(f, "produced_at", 0)
                    ),
                    default=0,
                )
                latencies = [
                    float(now_ms - f.produced_at)
                    for f in frames
                    if getattr(f, "produced_at", 0)
                ]
                metrics = verification.metrics_from_frames(
                    frames,
                    input_count=expected,
                    latencies_ms=latencies,
                    started_at=observation_started,
                    finished_at=time.monotonic(),
                    freshness_ms=float(freshness),
                    invalid_outputs=invalid,
                    missing_values=missing,
                    expected_values=expected,
                )
                verifier.add_round(metrics)
                new_frame_counts.append(new_frames)
                if index + 1 < rounds:
                    sleep(interval)
    except (ScoreReaderError, OSError) as exc:
        raise StepFailure(
            str(exc), transient=True, code="process_not_ready"
        ) from exc

    outcome = verification.evaluate(
        verifier, after_hours=_is_after_hours(ctx.options)
    )
    verification.record_outcome(
        ctx.conn,
        task_id=ctx.task_id,
        release_id=_target_release(ctx.conn, ctx.task_id),
        outcome=outcome,
        observed_at=_now_iso(),
    )
    ctx.log(
        "候选验证完成" if outcome.passed else "候选验证未通过",
        level="INFO" if outcome.passed else "ERROR",
        outcome=outcome.as_dict(),
        new_frames=new_frame_counts,
    )
    return {
        "passed": outcome.passed,
        "rounds": verifier.round_count,
        "checks": outcome.as_dict()["checks"],
        "window_exceeded": outcome.window_exceeded,
        "new_frames": new_frame_counts,
    }


def finish_observation(ctx: StepContext) -> dict:
    task = _task(ctx.conn, ctx.task_id)
    if task["status"] == workflow.VERIFYING:
        workflow.transition(
            ctx.conn, ctx.task_id, workflow.READY_TO_SWITCH, current_step="wait_confirmation"
        )
    return {"status": task["status"]}


def wait_confirmation(ctx: StepContext) -> dict:
    deadline = time.monotonic() + float(
        ctx.options.get("confirm_timeout")
        or _env_float("QSG_SCORING_CONFIRM_TIMEOUT", contracts.CONFIRM_TIMEOUT_S)
    )
    interval = float(ctx.options.get("poll_interval") or 2.0)
    while True:
        task = _task(ctx.conn, ctx.task_id)
        status = task["status"]
        if status == workflow.SUCCEEDED:
            return {"confirmed": True}
        if status in (
            workflow.CANCELLED,
            workflow.INTERRUPTED,
            workflow.ROLLED_BACK,
        ):
            raise StepCancelled(status)
        if status == workflow.FAILED:
            raise StepFailure(f"任务在等待确认时结束（{status}）", transient=False)
        if time.monotonic() >= deadline:
            raise StepFailure(
                "等待确认超时", transient=False, code="confirm_timeout"
            )
        time.sleep(interval)


def activate_release(ctx: StepContext) -> dict:
    from . import activation

    if _task(ctx.conn, ctx.task_id)["status"] == workflow.SUCCEEDED:
        state = release_state(ctx.conn)
        return {"release_id": state, "already": True}
    try:
        result = activation.activate_release(
            ctx.conn,
            task_id=ctx.task_id,
            release_id=_target_release(ctx.conn, ctx.task_id),
            actor="system",
        )
    except (activation.ActivationError, workflow.WorkflowError) as exc:
        raise StepFailure(str(exc), transient=False) from exc
    from . import consumer_runtime

    # 候选转正（停 Runner → role=main 重启，因子宿主不动）已在 activate_release()
    # 内完成；这里只负责通知消费者跟段，不能再停 main（那就是刚转正的链）。
    consumer_runtime.notify_activation(
        score_segment=result.score_segment,
        release_id=result.release_id,
        task_id=ctx.task_id,
        activation_seq=result.activation_seq,
    )
    # 真实清理（§7.5）：删掉不再被指针引用的旧正式段
    cleanup = activation.run_cleanup_step(ctx.conn, task_id=ctx.task_id)
    ctx.log(
        "正式版本已切换",
        release_id=result.release_id,
        seq=result.activation_seq,
        factor_segment=result.factor_segment,
        score_segment=result.score_segment,
        removed=len(cleanup.get("removed") or []),
        kept=len(cleanup.get("kept") or []),
    )
    return {**result.as_dict(), "cleanup": cleanup}


def cleanup_old_runtime(ctx: StepContext) -> dict:
    """§7.5 旧运行段回收：删掉不再被 `runtime_state` 引用的旧正式段。"""
    from . import activation

    result = activation.run_cleanup_step(ctx.conn, task_id=ctx.task_id)
    ctx.log(
        "旧运行段已清理",
        removed=len(result.get("removed") or []),
        kept=len(result.get("kept") or []),
    )
    return result


def release_state(conn) -> Optional[str]:
    row = conn.execute(
        "SELECT actual_release_id FROM runtime_state WHERE singleton_id = 1"
    ).fetchone()
    return row["actual_release_id"] if row else None


DEFAULT_HANDLERS: dict[str, Callable[[StepContext], Optional[dict]]] = {
    "prepare_upload": prepare_upload,
    "validate_factor": validate_factor,
    "validate_score": validate_score,
    "build_release": build_release,
    "start_candidate_factor": start_candidate_factor,
    "start_candidate_score": start_candidate_score,
    "warmup_candidate": warmup_candidate,
    "verify_candidate": verify_candidate,
    "finish_observation": finish_observation,
    "wait_confirmation": wait_confirmation,
    "activate_release": activate_release,
    "cleanup_old_runtime": cleanup_old_runtime,
}


def default_handlers() -> dict[str, Callable[[StepContext], Optional[dict]]]:
    return dict(DEFAULT_HANDLERS)


__all__ = ["DEFAULT_HANDLERS", "default_handlers", "release_state"]
