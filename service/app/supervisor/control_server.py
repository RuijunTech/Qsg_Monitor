"""supervisor 内网控制面（设计 §3.2、§12.3）。

安全边界：

- 只监听 `127.0.0.1`，不放公网；
- 所有请求必须带 `Authorization: Bearer <token>`，token 由父进程（FastAPI）
  启动时通过环境变量 `QSG_SUPERVISOR_TOKEN` 注入，子进程只读不落盘；
- ppid 变化（父进程死掉）→ 自行退出，避免孤儿进程继续写共享内存。
"""

from __future__ import annotations

import os
import signal
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from fastapi import Depends, FastAPI, Header, HTTPException, status
from pydantic import BaseModel, Field

from . import chain_registry

TOKEN_ENV = "QSG_SUPERVISOR_TOKEN"

PROCESS_RUNNING = "RUNNING"
PROCESS_STOPPED = "STOPPED"
PROCESS_FAILED = "FAILED"


class SupervisorError(RuntimeError):
    """控制面操作错误。"""


class UnknownProcess(SupervisorError):
    def __init__(self, name: str) -> None:
        super().__init__(f"未登记的进程：{name}")


@dataclass
class ManagedProcess:
    name: str
    pid: int
    role: str = "factor"  # factor | score | runner
    release_id: Optional[str] = None
    task_id: Optional[str] = None
    status: str = PROCESS_RUNNING
    started_at: str = ""
    last_heartbeat_at: Optional[str] = None
    detail: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "pid": self.pid,
            "role": self.role,
            "release_id": self.release_id,
            "task_id": self.task_id,
            "status": self.status,
            "started_at": self.started_at,
            "last_heartbeat_at": self.last_heartbeat_at,
            "detail": self.detail,
        }


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parent_alive(expected_ppid: int, provider: Callable[[], int] = os.getppid) -> bool:
    """父进程还在吗？ppid 被 init 收养（变成 1）即视为孤儿。"""
    try:
        current = provider()
    except OSError:  # pragma: no cover - 平台相关
        return False
    return current == expected_ppid and current > 1


@dataclass
class SupervisorState:
    token: str
    expected_ppid: int
    ppid_provider: Callable[[], int] = os.getppid
    shutdown_requested: bool = False
    processes: Dict[str, ManagedProcess] = field(default_factory=dict)
    started_at: str = field(default_factory=_now)
    started_monotonic: float = field(default_factory=time.monotonic)

    # ── 进程登记 ──────────────────────────────────────────────────────────
    def start_process(
        self,
        *,
        name: str,
        pid: int,
        role: str = "factor",
        release_id: Optional[str] = None,
        task_id: Optional[str] = None,
        detail: Optional[Dict[str, Any]] = None,
    ) -> ManagedProcess:
        existing = self.processes.get(name)
        if existing is not None and existing.status == PROCESS_RUNNING:
            if existing.pid == pid:
                return existing  # 幂等
            raise SupervisorError(f"进程 {name} 已在运行（pid={existing.pid}）")
        proc = ManagedProcess(
            name=name,
            pid=pid,
            role=role,
            release_id=release_id,
            task_id=task_id,
            started_at=_now(),
            detail=dict(detail or {}),
        )
        self.processes[name] = proc
        return proc

    def stop_process(self, name: str) -> ManagedProcess:
        proc = self.processes.get(name)
        if proc is None:
            raise UnknownProcess(name)
        proc.status = PROCESS_STOPPED
        return proc

    def heartbeat(self, name: str, *, status_value: Optional[str] = None) -> ManagedProcess:
        proc = self.processes.get(name)
        if proc is None:
            raise UnknownProcess(name)
        proc.last_heartbeat_at = _now()
        if status_value:
            proc.status = status_value
        return proc

    def status(self) -> Dict[str, Any]:
        return {
            "state": "STOPPING" if self.shutdown_requested else "RUNNING",
            "pid": os.getpid(),
            "parent_pid": self.expected_ppid,
            "parent_alive": parent_alive(self.expected_ppid, self.ppid_provider),
            "started_at": self.started_at,
            "uptime_s": round(time.monotonic() - self.started_monotonic, 3),
            "processes": [p.as_dict() for p in self.processes.values()],
        }

    def running_names(self) -> List[str]:
        return sorted(
            p.name for p in self.processes.values() if p.status == PROCESS_RUNNING
        )


# ── 请求模型 ────────────────────────────────────────────────────────────────


class StartRequest(BaseModel):
    name: str = Field(min_length=1)
    pid: int = Field(gt=0)
    role: str = "factor"
    release_id: Optional[str] = None
    task_id: Optional[str] = None
    detail: Dict[str, Any] = {}


class StopRequest(BaseModel):
    name: str = Field(min_length=1)
    reason: Optional[str] = None


class HeartbeatRequest(BaseModel):
    name: str = Field(min_length=1)
    status: Optional[str] = None


class ChainStartRequest(BaseModel):
    spec: Dict[str, Any]
    timeout: float = Field(default=60.0, gt=0)


class ChainStopRoleRequest(BaseModel):
    role: str


class RotateScoreRequest(BaseModel):
    task_id: str
    role: str


class PromoteChainRequest(BaseModel):
    task_id: str = Field(min_length=1)
    release_id: Optional[str] = None


class ValidateFactorRequest(BaseModel):
    path: str
    sha256: Optional[str] = None
    abi_version: int = 1


class ValidateScoreRequest(BaseModel):
    path: str
    sha256: str


class ChainStopRequest(BaseModel):
    task_id: str = Field(min_length=1)
    role: str = Field(min_length=1)
    # 失败/取消收口：停链的同时回收该任务的段与运行配置
    purge: bool = False


def _sync_heartbeat(name: str, heartbeat_at: Optional[str]) -> None:
    """把 Runner 心跳写进 `runtime_instances`（P3-10 观测用）。"""
    registry = _REGISTRY_REF.get("registry")
    if registry is None:
        return
    with registry.conn:
        registry.conn.execute(
            "UPDATE runtime_instances SET last_heartbeat_at = ?, status = 'RUNNING' "
            "WHERE name = ?",
            (heartbeat_at, name),
        )


#: create_app 注入的 registry 引用（heartbeat 落库用；测试可不设置）。
_REGISTRY_REF: Dict[str, Any] = {}


def create_app(
    token: str,
    *,
    expected_ppid: Optional[int] = None,
    ppid_provider: Callable[[], int] = os.getppid,
    registry: Optional[chain_registry.ChainRegistry] = None,
) -> FastAPI:
    """构造控制面 app（测试可直接用 TestClient 注入）。"""
    if not token:
        raise SupervisorError("supervisor token 不能为空")
    state = SupervisorState(
        token=token,
        expected_ppid=os.getppid() if expected_ppid is None else expected_ppid,
        ppid_provider=ppid_provider,
    )
    app = FastAPI(title="qsg-scoring-supervisor", version="0.1.0")
    app.state.supervisor = state

    def require_token(authorization: Optional[str] = Header(default=None)) -> None:
        expected = f"Bearer {state.token}"
        if authorization != expected:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid supervisor token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    @app.get("/status", dependencies=[Depends(require_token)])
    def get_status() -> Dict[str, Any]:
        return state.status()

    @app.post("/start", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_token)])
    def start(req: StartRequest) -> Dict[str, Any]:
        try:
            proc = state.start_process(
                name=req.name,
                pid=req.pid,
                role=req.role,
                release_id=req.release_id,
                task_id=req.task_id,
                detail=req.detail,
            )
        except SupervisorError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc
        return proc.as_dict()

    @app.post("/stop", dependencies=[Depends(require_token)])
    def stop(req: StopRequest) -> Dict[str, Any]:
        try:
            proc = state.stop_process(req.name)
        except UnknownProcess as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        return proc.as_dict()

    @app.post("/heartbeat", dependencies=[Depends(require_token)])
    def heartbeat(req: HeartbeatRequest) -> Dict[str, Any]:
        try:
            proc = state.heartbeat(req.name, status_value=req.status)
        except UnknownProcess as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        try:
            _sync_heartbeat(proc.name, proc.last_heartbeat_at)
        except Exception:  # noqa: BLE001 - 心跳落库失败不阻断存活
            pass
        return {"name": proc.name, "last_heartbeat_at": proc.last_heartbeat_at}

    if registry is not None:
        _REGISTRY_REF["registry"] = registry

    def get_registry() -> chain_registry.ChainRegistry:
        nonlocal registry
        if registry is None:
            from ..scoring import control_db

            registry = chain_registry.ChainRegistry(control_db.connect())
            app.state.chain_registry = registry
        return registry

    @app.get("/chains", dependencies=[Depends(require_token)])
    def list_chains() -> Dict[str, Any]:
        return {"chains": get_registry().status()}

    @app.post(
        "/chains/start",
        status_code=status.HTTP_201_CREATED,
        dependencies=[Depends(require_token)],
    )
    def start_chain(req: ChainStartRequest) -> Dict[str, Any]:
        try:
            return get_registry().start(req.spec, timeout=req.timeout)
        except chain_registry.ChainSpecError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc

    @app.post("/chains/stop", dependencies=[Depends(require_token)])
    def stop_chain(req: ChainStopRequest) -> Dict[str, Any]:
        try:
            return get_registry().stop(req.task_id, req.role, purge=req.purge)
        except chain_registry.ChainNotRunning as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc

    @app.post("/chains/stop-role", dependencies=[Depends(require_token)])
    def stop_role(req: ChainStopRoleRequest) -> Dict[str, Any]:
        if req.role not in chain_registry.ROLES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"role 必须是 {chain_registry.ROLES} 之一",
            )
        return {"stopped": get_registry().stop_role(req.role)}

    @app.post("/chains/promote", dependencies=[Depends(require_token)])
    def promote_chain(req: PromoteChainRequest) -> Dict[str, Any]:
        try:
            return get_registry().promote(req.task_id, release_id=req.release_id)
        except chain_registry.ChainNotRunning as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc
        except chain_registry.ChainSpecError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)
            ) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail=str(exc)
            ) from exc

    @app.post("/chains/rotate-score", dependencies=[Depends(require_token)])
    def rotate_score(req: RotateScoreRequest) -> Dict[str, Any]:
        try:
            return get_registry().rotate_score(req.task_id, req.role)
        except chain_registry.ChainNotRunning as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
            ) from exc

    @app.post("/validate/factor", dependencies=[Depends(require_token)])
    def validate_factor(req: ValidateFactorRequest) -> Dict[str, Any]:
        from ..scoring import validator

        try:
            result = validator.validate_factor_file(
                req.path, expected_sha256=req.sha256, expected_abi=req.abi_version
            )
        except validator.ValidatorUnavailable as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
            ) from exc
        except validator.ValidatorError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)
            ) from exc
        return {
            "ok": result.ok,
            "path": result.path,
            "sha256": result.sha256,
            "architecture": result.architecture,
            "missing_symbols": list(result.missing_symbols),
            "abi_symbol_present": result.abi_symbol_present,
            "runtime_abi_version": result.runtime_abi_version,
            "errors": list(result.errors),
        }

    @app.post("/validate/score", dependencies=[Depends(require_token)])
    def validate_score(req: ValidateScoreRequest) -> Dict[str, Any]:
        from ..scoring import pyz

        try:
            expanded = pyz.extract_pyz(req.path, req.sha256)
            result = pyz.require_valid_pyz(expanded)
        except pyz.PyzInvalid as exc:
            return {
                "ok": False,
                "expanded": "",
                "entry": "",
                "errors": [str(exc)],
            }
        except pyz.PyzError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)
            ) from exc
        return {
            "ok": result.ok,
            "expanded": result.expanded,
            "entry": result.entry,
            "output_rows": result.output_rows,
            "output_columns": list(result.output_columns),
            "contract": result.contract,
            "errors": list(result.errors),
        }

    @app.post("/chains/reap", dependencies=[Depends(require_token)])
    def reap_chains() -> Dict[str, Any]:
        return {"reaped": get_registry().reap()}

    @app.post("/shutdown", dependencies=[Depends(require_token)])
    def shutdown() -> Dict[str, Any]:
        state.shutdown_requested = True
        if registry is not None:
            registry.stop_all()
        return {"state": "STOPPING", "running": state.running_names()}

    return app


def start_ppid_watchdog(
    state: SupervisorState,
    *,
    interval: float = 1.0,
    on_orphan: Optional[Callable[[], None]] = None,
) -> threading.Thread:
    """父进程消失时请求关停（默认向自身发 SIGTERM）。"""

    def _loop() -> None:
        while not state.shutdown_requested:
            if not parent_alive(state.expected_ppid, state.ppid_provider):
                state.shutdown_requested = True
                if on_orphan is not None:
                    on_orphan()
                else:  # pragma: no cover - 真实进程路径
                    os.kill(os.getpid(), signal.SIGTERM)
                return
            time.sleep(interval)

    thread = threading.Thread(target=_loop, name="ppid-watchdog", daemon=True)
    thread.start()
    return thread
