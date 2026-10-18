"""候选/正式链路编排（P3-09）。

一条链路 = 因子段 + 分数段 + 因子进程 + Runner 进程。supervisor 负责：

1. 按 D10 的固定命名建段（因子段 `qsg_factors_<role>_<task_id>`、
   分数段 `qsg_score_<role>_<task_id>_<seq>`）；
2. 写 `segments/<name>.flink` 与 `runner/runner-config.json`（不可变）；
3. 先起因子进程（`--segment-name` 对齐段名）并等就绪，再起 Runner；
4. 失败/停止时逆序收尾并释放本任务段。

本模块只做编排，不读 SQLite 业务状态之外的东西；进程生命周期由
`process_manager.ProcessManager` 负责（落 `runtime_instances`、写 `task_logs`）。
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from ..runner import config as runner_config
from ..scoring import layout, segments as score_segments
from . import segment_manager, process_manager
from .process_manager import (
    ManagedProcess,
    ProcessManager,
    ProcessSpec,
    factor_flink_ready,
)

FACTOR_BIN_ENV = "QSG_SIGNAL_LIVE_BIN"
FACTOR_BIN_NAME = "qsg-signal-live"

logger = logging.getLogger("qsg.supervisor.chain")


def factor_table_path(segment: str) -> str:
    """因子快照表的绝对路径。

    宿主用 `shm_open` 建表，恒落在 `/dev/shm`，不认 `QSG_SHM_DIR`；该变量
    只用于 Python 侧的测试段目录。若把裸段名交给 Runner，它会按
    `QSG_SHM_DIR` 解析，读到 `segment_manager` 建的空表（0 个槽）。
    """
    name = str(segment)
    if name.startswith("/"):
        return name
    return str(Path(process_manager.SHM_ROOT) / name)


class ChainError(RuntimeError):
    """链路准备/启动失败。"""


def default_factor_bin_path() -> Path:
    """仓库同级 `qsg-aggregation` 的 release 产物路径（也用于报错提示）。"""
    repo_root = Path(__file__).resolve().parents[3]
    return repo_root.parent / "qsg-aggregation" / "target" / "release" / FACTOR_BIN_NAME


def factor_bin_candidates() -> list[Path]:
    """仓库同级的 `qsg-aggregation` 构建产物（开发/单机部署）。"""
    release = default_factor_bin_path()
    target = release.parent.parent
    return [release, target / "debug" / FACTOR_BIN_NAME]


def _as_executable(value: str) -> Optional[str]:
    """把裸命令名/路径解析成可执行文件路径；解析不到返回 None。"""
    value = value.strip()
    if not value:
        return None
    looks_like_path = os.sep in value or "/" in value
    if looks_like_path:
        path = Path(value).expanduser()
        return str(path) if path.is_file() and os.access(path, os.X_OK) else None
    return shutil.which(value)


def resolve_factor_bin(explicit: Optional[str] = None) -> str:
    """解析因子宿主二进制的绝对路径。

    顺序：显式参数 → `QSG_SIGNAL_LIVE_BIN` → 仓库同级 `qsg-aggregation`
    的 release/debug 产物 → `PATH`。都找不到时抛 :class:`ChainError`
    （交给调用方转成可读的 4xx，而不是 spawn 时的 `[Errno 2]`）。

    显式值/环境变量指向不可执行文件时直接报错，不再回退——部署时写错
    路径应当在启动链路时立刻暴露，而不是悄悄换用另一份二进制。
    """
    if explicit:
        resolved = _as_executable(str(explicit))
        if resolved is None:
            raise ChainError(
                f"因子宿主不可执行：{explicit}（来自链路请求 factor_bin）"
            )
        return resolved

    env_bin = os.getenv(FACTOR_BIN_ENV, "")
    if env_bin.strip():
        resolved = _as_executable(env_bin)
        if resolved is None:
            raise ChainError(
                f"因子宿主不可执行：{env_bin}（来自 {FACTOR_BIN_ENV}）"
            )
        return resolved

    for candidate in factor_bin_candidates():
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)

    on_path = shutil.which(FACTOR_BIN_NAME)
    if on_path:
        return on_path

    expected = default_factor_bin_path()
    raise ChainError(
        f"找不到因子宿主 {FACTOR_BIN_NAME}：请设置 {FACTOR_BIN_ENV}，"
        f"或构建 {expected}（qsg-aggregation: cargo build -p factor-live --release）"
    )


@dataclass
class ChainParams:
    task_id: str
    role: str
    release_id: str
    factor_manifest: Path
    algorithm_path: Path
    expanded_path: Path
    db_root: Path
    date: str
    supervisor_url: str
    supervisor_token: str
    factor_segment: str
    score_segment: str
    score_segment_id: str
    factor_flink: Path
    score_path: Path
    runner_config_path: Path
    log_dir: Path
    # 由 `resolve_factor_bin()` 解析成绝对路径；直接构造 ChainParams 时也可传裸命令名。
    factor_bin: str = FACTOR_BIN_NAME
    python_bin: str = field(default_factory=lambda: sys.executable)
    factor_slot_count: int = segment_manager.DEFAULT_SLOT_COUNT
    factor_slot_size: int = segment_manager.DEFAULT_SLOT_SIZE
    score_capacity: int = 65536
    score_base_seq: int = 1
    heartbeat_interval_seconds: float = 2.0
    strategy_id: str = "limit_up"
    # 候选转正时进程不重启（因子宿主）或换名重启（Runner），
    # 所以进程名不能再由 role 推导；为空时仍按 `factor_<role>_<task>` 生成。
    factor_process_name: Optional[str] = None
    runner_process_name: Optional[str] = None

    def runner_config(self) -> runner_config.RunnerConfig:
        return runner_config.RunnerConfig(
            task_id=self.task_id,
            release_id=self.release_id,
            role=self.role,
            algorithm_path=self.algorithm_path,
            expanded_path=self.expanded_path,
            factor_shared_memory=factor_table_path(self.factor_segment),
            score_shared_memory=self.score_segment,
            score_segment_id=self.score_segment_id,
            input_schema_version=4,
            output_schema_version=1,
            log_path=self.log_dir / f"runner_{self.task_id}.log",
            heartbeat_interval_seconds=self.heartbeat_interval_seconds,
            strategy_id=self.strategy_id,
            score_capacity=self.score_capacity,
            score_base_seq=self.score_base_seq,
            trade_date=int(self.date) if str(self.date).isdigit() else 0,
        )

    def factor_command(self) -> list[str]:
        return [
            self.factor_bin,
            "--db-root",
            str(self.db_root),
            "--date",
            self.date,
            "--manifest",
            str(self.factor_manifest),
            "--segment",
            str(self.factor_flink),
            "--segment-name",
            self.factor_segment,
            "--slots",
            str(self.factor_slot_count),
            "--slot-size",
            str(self.factor_slot_size),
            "--no-close-check",
        ]

    def runner_command(self) -> list[str]:
        return [
            self.python_bin,
            "-m",
            "app.runner",
            "--config",
            str(self.runner_config_path),
        ]


class Chain:
    def __init__(
        self,
        conn=None,
        params: Optional[ChainParams] = None,
        *,
        manager: Optional[ProcessManager] = None,
        spawn: Optional[Callable] = None,
        clock: Callable[[], float] = None,
    ) -> None:
        if params is None:
            raise ChainError("缺少 ChainParams")
        self.conn = conn
        self.params = params
        if manager is not None:
            self.manager = manager
        else:
            kwargs = {}
            if spawn is not None:
                kwargs["spawn"] = spawn
            if clock is not None:
                kwargs["clock"] = clock
            self.manager = ProcessManager(conn, **kwargs)
        self.factor_process: Optional[ManagedProcess] = None
        self.runner_process: Optional[ManagedProcess] = None

    @property
    def factor_name(self) -> str:
        return (
            self.params.factor_process_name
            or f"factor_{self.params.role}_{self.params.task_id}"
        )

    @property
    def runner_name(self) -> str:
        return (
            self.params.runner_process_name
            or f"runner_{self.params.role}_{self.params.task_id}"
        )

    @staticmethod
    def _score_header(path: Path) -> Optional[score_segments.ScoreHeader]:
        """读段头；文件不可读/格式非法时返回 None（当作可复用）。"""
        try:
            with open(path, "rb") as fh:
                raw = fh.read(score_segments.SCORE_HEADER_SIZE)
            return score_segments.unpack_header(raw)
        except (OSError, score_segments.SegmentFormatError):
            return None

    def prepare(self) -> None:
        """建段 + 写 runner 配置（幂等：已存在则复用，不覆盖运行中的段）。"""
        params = self.params
        flink = params.factor_flink
        if not flink.exists():
            segment = segment_manager.create_factor_segment(
                role=params.role,
                task_id=params.task_id,
                slot_count=params.factor_slot_count,
                slot_size=params.factor_slot_size,
            )
            flink = segment.flink_path
        params.factor_flink = flink

        if not params.score_path.exists():
            score = segment_manager.create_score_segment(
                role=params.role,
                task_id=params.task_id,
                seq=int(params.score_segment.rsplit("_", 1)[-1]),
                release_id=params.release_id,
                capacity=params.score_capacity,
                base_seq=params.score_base_seq,
                conn=self.conn,
            )
            params.score_path = score.path
        else:
            # 旧版本建的段是追加布局（`SCORE_LAYOUT_APPEND`），槽位写者无法复用，
            # 这里就地升级到下一段（supervisor 独占建段权限，D10）。
            header = self._score_header(params.score_path)
            if header is not None and not header.slot_layout:
                seq = int(params.score_segment.rsplit("_", 1)[-1]) + 1
                # 跳过已存在的段名（失败重试留下的文件，supervisor 拒绝覆盖）
                while (
                    segment_manager.shm_dir()
                    / segment_manager.score_segment_name(
                        params.role, params.task_id, seq
                    )
                ).exists():
                    seq += 1
                score = segment_manager.create_score_segment(
                    role=params.role,
                    task_id=params.task_id,
                    seq=seq,
                    release_id=params.release_id,
                    capacity=params.score_capacity,
                    base_seq=params.score_base_seq,
                    layout=score_segments.SCORE_LAYOUT_SLOT,
                    conn=self.conn,
                )
                logger.info(
                    "分数段布局升级：%s → %s（槽位布局，不再轮转）",
                    params.score_segment,
                    score.name,
                )
                params.score_segment = score.name
                params.score_segment_id = score.name
                params.score_path = score.path

        layout.write_json(
            params.runner_config_path, params.runner_config().as_dict()
        )

    def _spec(self, process_type: str, name: str, command: list[str]) -> ProcessSpec:
        params = self.params
        env = {}
        if process_type == "runner":
            env = {
                "QSG_SUPERVISOR_URL": params.supervisor_url,
                "QSG_SUPERVISOR_TOKEN": params.supervisor_token,
            }
        return ProcessSpec(
            name=name,
            release_id=params.release_id,
            role=params.role,
            command=tuple(command),
            log_path=params.log_dir / f"{name}.log",
            task_id=params.task_id,
            process_type=process_type,
            factor_shared_memory=params.factor_segment,
            score_shared_memory=params.score_segment,
            score_segment_id=params.score_segment_id,
            env=env,
        )

    def start(
        self,
        *,
        ready_timeout: float = 60.0,
        ready_check: Optional[Callable[[], bool]] = None,
    ) -> tuple[ManagedProcess, ManagedProcess]:
        params = self.params
        # 先做二进制预检：避免先建段/写配置，再在 spawn 时抛 `[Errno 2]`。
        if _as_executable(params.factor_bin) is None:
            raise ChainError(
                f"因子宿主不可执行：{params.factor_bin}；"
                f"请设置 {FACTOR_BIN_ENV} 或构建 {default_factor_bin_path()}"
            )
        self.prepare()
        self.factor_process = self.manager.start(
            self._spec("factor", self.factor_name, params.factor_command())
        )
        check = ready_check or (lambda: factor_flink_ready(params.factor_flink))
        if not self.manager.wait_ready(
            self.factor_name, timeout=ready_timeout, check=check
        ):
            health = self.manager.health(self.factor_name)
            log_path = params.log_dir / f"{self.factor_name}.log"
            self.stop()
            if health.get("running"):
                detail = "进程存活但因子段未就绪"
            else:
                detail = f"进程已退出 exit_code={health.get('exit_code')}"
            raise ChainError(
                f"因子进程未在 {ready_timeout}s 内就绪：{self.factor_name}"
                f"（{detail}；日志 {log_path}）"
            )
        self.runner_process = self.manager.start(
            self._spec("runner", self.runner_name, params.runner_command())
        )
        return self.factor_process, self.runner_process

    def stop(self) -> None:
        """逆序停进程；进程已退出也继续收尾。"""
        for managed in (self.runner_process, self.factor_process):
            if managed is None:
                continue
            try:
                self.manager.stop(managed.name)
            except process_manager.ProcessError:
                pass
        self.runner_process = None
        self.factor_process = None

    def reap(self) -> list[dict]:
        return self.manager.reap()

    def status(self) -> dict:
        return {
            "task_id": self.params.task_id,
            "role": self.params.role,
            "factor_segment": self.params.factor_segment,
            "score_segment": self.params.score_segment,
            "factor": self.manager.health(self.factor_name)
            if self.manager.get(self.factor_name)
            else None,
            "runner": self.manager.health(self.runner_name)
            if self.manager.get(self.runner_name)
            else None,
        }
