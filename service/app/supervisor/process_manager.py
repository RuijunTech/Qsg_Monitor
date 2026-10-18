"""受管进程（P3-03）：因子进程 / Runner 的启动、看护、停止。

只有 supervisor 调用本模块（决策 D10）。职责边界：

- 生成进程命令、重定向日志、登记 `runtime_instances`；
- 存活检测 / 崩溃回收 / SIGTERM→SIGKILL 兜底；
- 就绪判定（因子段表头可读且至少一个槽位被写过）。

**不做**业务判断：版本、段指针、任务状态一律由调用方（workflow/runtime_state）
决定，进程管理器只报告事实。
"""

from __future__ import annotations

import logging
import mmap
import os
import signal
import sqlite3
import struct
import subprocess
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable, Optional

logger = logging.getLogger(__name__)

FACTOR_MAGIC = 0x46534131  # "FSA1"
FACTOR_HEADER_SIZE = 16
# hlib 宿主用 POSIX shm（`shm_open`）建表，Linux 上恒为 /dev/shm/<name>；
# 与 hlib 读端（FactorTableReader）保持一致，不跟随 QSG_SHM_DIR（后者只用于测试段目录）。
SHM_ROOT = "/dev/shm"

STATUS_RUNNING = "RUNNING"
STATUS_STOPPED = "STOPPED"
STATUS_CRASHED = "CRASHED"


class ProcessError(RuntimeError):
    """进程无法启动/停止/重复登记。"""


@dataclass(frozen=True)
class ProcessSpec:
    name: str
    release_id: str
    role: str
    command: tuple[str, ...]
    log_path: Path
    task_id: Optional[str] = None
    process_type: str = "factor"
    factor_shared_memory: Optional[str] = None
    score_shared_memory: Optional[str] = None
    score_segment_id: Optional[str] = None
    env: dict[str, str] = field(default_factory=dict)

    def as_command(self) -> list[str]:
        return list(self.command)


@dataclass
class ManagedProcess:
    spec: ProcessSpec
    popen: subprocess.Popen
    runtime_id: str
    started_at: float
    log_handle: object
    status: str = STATUS_RUNNING

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def pid(self) -> Optional[int]:
        return self.popen.pid


def factor_segment_ready(path: str | Path, *, min_written_slots: int = 1) -> bool:
    """表头合法（FSA1/version=1）且已写入 >= N 个槽位。

    `path` 是**段文件本身**（通常 `/dev/shm/<name>`）。宿主写的是 flink
    指针文件时用 :func:`factor_flink_ready`（链路就绪判定走这个）。
    """
    file_path = Path(path)
    try:
        with file_path.open("rb") as fh:
            size = os.fstat(fh.fileno()).st_size
            if size < FACTOR_HEADER_SIZE:
                return False
            with mmap.mmap(fh.fileno(), 0, prot=mmap.PROT_READ) as mm:
                magic, version, slot_count, slot_size = struct.unpack_from(
                    "<IIII", mm, 0
                )
                if magic != FACTOR_MAGIC or version != 1:
                    return False
                if (
                    slot_count == 0
                    or slot_size < 64
                    or size < FACTOR_HEADER_SIZE + slot_count * slot_size
                ):
                    return False
                written = 0
                for index in range(slot_count):
                    offset = FACTOR_HEADER_SIZE + index * slot_size
                    if int.from_bytes(mm[offset:offset + 8], "little") != 0:
                        written += 1
                        if written >= min_written_slots:
                            return True
                return written >= min_written_slots
    except (FileNotFoundError, OSError, ValueError):
        return False


def resolve_flink_target(
    flink_path: str | Path, *, shm_root: str | Path = SHM_ROOT
) -> Optional[Path]:
    """把 flink 指针文件解析成段文件路径（内容为段名，可带前导 `/`）。"""
    try:
        segment = Path(flink_path).read_text(encoding="utf-8").strip()
    except (FileNotFoundError, OSError, UnicodeDecodeError):
        return None
    if not segment:
        return None
    return Path(shm_root) / segment.lstrip("/")


def factor_flink_ready(
    flink_path: str | Path,
    *,
    min_written_slots: int = 1,
    shm_root: str | Path = SHM_ROOT,
) -> bool:
    """按 flink 指针判定因子段就绪（与 hlib 读端同样的解析规则）。"""
    target = resolve_flink_target(flink_path, shm_root=shm_root)
    if target is None:
        return False
    return factor_segment_ready(target, min_written_slots=min_written_slots)


class ProcessManager:
    """内存进程表 + `runtime_instances` 落库；可注入 spawn 以便测试。"""

    def __init__(
        self,
        conn: Optional[sqlite3.Connection] = None,
        *,
        poll_interval: float = 0.05,
        spawn: Callable[..., subprocess.Popen] = subprocess.Popen,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.conn = conn
        self.poll_interval = poll_interval
        self._spawn = spawn
        self._clock = clock
        self._processes: dict[str, ManagedProcess] = {}

    # ---- 查询 ----

    def list(self) -> list[str]:
        return sorted(self._processes)

    def get(self, name: str) -> Optional[ManagedProcess]:
        return self._processes.get(name)

    def is_running(self, name: str) -> bool:
        managed = self._processes.get(name)
        return managed is not None and managed.popen.poll() is None

    def health(self, name: str) -> dict:
        managed = self._processes.get(name)
        if managed is None:
            return {"name": name, "registered": False, "running": False}
        code = managed.popen.poll()
        return {
            "name": name,
            "registered": True,
            "running": code is None,
            "pid": managed.pid,
            "exit_code": code,
            "uptime_seconds": round(self._clock() - managed.started_at, 3),
            "role": managed.spec.role,
            "release_id": managed.spec.release_id,
            "task_id": managed.spec.task_id,
        }

    # ---- 生命周期 ----

    def start(self, spec: ProcessSpec) -> ManagedProcess:
        existing = self._processes.get(spec.name)
        if existing is not None and existing.popen.poll() is None:
            raise ProcessError(f"进程已在运行：{spec.name} (pid={existing.pid})")

        log_path = Path(spec.log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = log_path.open("ab")
        env = dict(os.environ)
        env.update(spec.env)
        try:
            popen = self._spawn(
                spec.as_command(),
                stdin=subprocess.DEVNULL,
                stdout=log_handle,
                stderr=subprocess.STDOUT,
                env=env,
                start_new_session=True,  # supervisor 先死也不连带杀子进程（由 ppid 看护兜底）
            )
        except OSError as exc:
            log_handle.close()
            raise ProcessError(
                f"启动进程失败：{spec.name}（{spec.command[0]}）：{exc}"
            ) from exc

        runtime_id = str(uuid.uuid4())
        managed = ManagedProcess(
            spec=spec,
            popen=popen,
            runtime_id=runtime_id,
            started_at=self._clock(),
            log_handle=log_handle,
        )
        self._processes[spec.name] = managed
        self._insert_instance(managed)
        logger.info(
            "已启动 %s type=%s pid=%s role=%s release=%s",
            spec.name,
            spec.process_type,
            popen.pid,
            spec.role,
            spec.release_id,
        )
        return managed

    def restart(self, name: str) -> ManagedProcess:
        managed = self._processes.get(name)
        if managed is None:
            raise ProcessError(f"未登记的进程：{name}")
        spec = managed.spec
        self.stop(name, reason="restart")
        return self.start(spec)

    def update_role(self, name: str, role: str) -> bool:
        """原地改记账角色（进程不重启）。

        候选转正时因子宿主不需要重启（同一 release、同一段），但它的
        `runtime_instances.role` 必须同步成 `main`，否则看板/告警仍按候选口径。
        """
        managed = self._processes.get(name)
        if managed is None:
            return False
        managed.spec = replace(managed.spec, role=role)
        if self.conn is not None:
            with self.conn:
                self.conn.execute(
                    "UPDATE runtime_instances SET role = ? WHERE runtime_id = ?",
                    (role, managed.runtime_id),
                )
        return True

    def stop(self, name: str, *, timeout: float = 10.0, reason: str = "stop") -> bool:
        """先 SIGTERM，超时再 SIGKILL；返回是否原本在运行。"""
        managed = self._processes.get(name)
        if managed is None:
            return False
        was_running = managed.popen.poll() is None
        if was_running:
            try:
                managed.popen.send_signal(signal.SIGTERM)
            except ProcessLookupError:
                pass
            if not self._wait_exit(managed.popen, timeout):
                logger.warning("%s 未在 %.1fs 内退出，发送 SIGKILL", name, timeout)
                try:
                    managed.popen.kill()
                except ProcessLookupError:
                    pass
                self._wait_exit(managed.popen, 5.0)
        exit_code = managed.popen.poll()
        # 主动停止一律记 STOPPED（退出码可能是 -15）；崩溃判定只在 reap() 里做
        managed.status = STATUS_STOPPED
        self._close_log(managed)
        self._update_instance(managed, managed.status, exit_code, reason=reason)
        logger.info("已停止 %s reason=%s exit=%s", name, reason, exit_code)
        return was_running

    def stop_all(self, *, timeout: float = 10.0, reason: str = "shutdown") -> list[str]:
        stopped = [name for name in list(self._processes) if self.stop(name, timeout=timeout, reason=reason)]
        return stopped

    def reap(self) -> list[dict]:
        """回收已退出进程（更新内存状态与 DB），返回变化明细。"""
        changed = []
        for name, managed in list(self._processes.items()):
            code = managed.popen.poll()
            if code is None or managed.status != STATUS_RUNNING:
                continue
            managed.status = STATUS_STOPPED if code == 0 else STATUS_CRASHED
            self._close_log(managed)
            self._update_instance(managed, managed.status, code, reason="reap")
            changed.append({"name": name, "exit_code": code, "status": managed.status})
            logger.warning("进程 %s 已退出 exit=%s status=%s", name, code, managed.status)
        return changed

    def wait_ready(
        self,
        name: str,
        *,
        timeout: float,
        check: Callable[[], bool] = lambda: True,
        interval: Optional[float] = None,
    ) -> bool:
        """轮询就绪：进程仍存活 且 check() 为真；超时返回 False。"""
        managed = self._processes.get(name)
        if managed is None:
            raise ProcessError(f"未登记的进程：{name}")
        deadline = self._clock() + timeout
        interval = interval or self.poll_interval
        while self._clock() < deadline:
            if managed.popen.poll() is not None:
                return False
            if check():
                return True
            time.sleep(interval)
        return managed.popen.poll() is None and check()

    # ---- DB ----

    def _insert_instance(self, managed: ManagedProcess) -> None:
        if self.conn is None:
            return
        spec = managed.spec
        with self.conn:
            self.conn.execute(
                """INSERT INTO runtime_instances
                   (runtime_id, task_id, release_id, role, process_type, pid,
                    factor_shared_memory, score_shared_memory, score_segment_id,
                    status, started_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, strftime('%Y-%m-%dT%H:%M:%fZ','now'))""",
                (
                    managed.runtime_id,
                    spec.task_id,
                    spec.release_id,
                    spec.role,
                    spec.process_type,
                    managed.popen.pid,
                    spec.factor_shared_memory,
                    spec.score_shared_memory,
                    spec.score_segment_id,
                    STATUS_RUNNING,
                ),
            )

    def _update_instance(
        self,
        managed: ManagedProcess,
        status: str,
        exit_code: Optional[int],
        *,
        reason: str,
    ) -> None:
        if self.conn is None:
            return
        with self.conn:
            self.conn.execute(
                "UPDATE runtime_instances SET status = ?, "
                "stopped_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE runtime_id = ?",
                (status, managed.runtime_id),
            )
            if managed.spec.task_id:
                from ..scoring.workflow import append_log

                append_log(
                    self.conn,
                    managed.spec.task_id,
                    level="WARNING" if status == STATUS_CRASHED else "INFO",
                    event_type="process." + status.lower(),
                    message=f"{managed.spec.name} {status}",
                    details={
                        "name": managed.spec.name,
                        "pid": managed.pid,
                        "exit_code": exit_code,
                        "reason": reason,
                    },
                )

    @staticmethod
    def _wait_exit(popen: subprocess.Popen, timeout: float) -> bool:
        try:
            popen.wait(timeout=timeout)
            return True
        except subprocess.TimeoutExpired:
            return False

    @staticmethod
    def _close_log(managed: ManagedProcess) -> None:
        handle = managed.log_handle
        if handle is not None and not getattr(handle, "closed", False):
            try:
                handle.close()
            except OSError:
                pass


def sleep_command(seconds: float = 60.0) -> tuple[str, ...]:
    """测试/占位用命令：真实因子进程命令由 P3-09 生成。"""
    import sys

    return (sys.executable, "-c", f"import time; time.sleep({seconds})")
