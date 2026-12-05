"""旧链路下线（P4-07）：预检 + 审计。

FastAPI 进程内打分（旧链路）**已删除**：现在只有 supervisor + Runner + 分数段这一条
打分链路。`legacy_enabled()` / `runtime_mode()` 保留为审计与调用方的稳定接口，恒定返回
「旧链路关闭 / runner」，避免历史脚本读 `QSG_SCORE_ENABLED` 得到误导性结果。

本模块只负责**判定新链路是否就绪**、记录审计与给出可执行清单，不 import 打分实现。
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import audit, runtime_state
from .control_db import runtime_dir


def runtime_mode() -> str:
    """打分链路模式：恒为 ``runner``（FastAPI 进程内打分已删除）。"""
    return "runner"


def legacy_enabled() -> bool:
    """旧进程内打分是否仍开启：恒为 ``False``（实现已删除，env 不再生效）。"""
    return False


@dataclass
class CutoverReport:
    legacy_enabled: bool
    new_chain_ready: bool
    actual_release_id: Optional[str]
    runtime_state: str
    score_segment: Optional[str]
    segment_present: bool
    blocking: list[str] = field(default_factory=list)

    @property
    def can_disable_legacy(self) -> bool:
        return self.new_chain_ready and not self.blocking

    def as_dict(self) -> dict:
        return {
            "legacy_enabled": self.legacy_enabled,
            "runtime_mode": runtime_mode(),
            "new_chain_ready": self.new_chain_ready,
            "actual_release_id": self.actual_release_id,
            "runtime_state": self.runtime_state,
            "score_segment": self.score_segment,
            "segment_present": self.segment_present,
            "can_disable_legacy": self.can_disable_legacy,
            "blocking": self.blocking,
            "next_step": (
                "旧链路已删除，无需操作"
                if self.can_disable_legacy
                else "先完成升级切换，确认新链路在产出分数"
            ),
        }


def _segment_path(name: Optional[str]) -> Optional[Path]:
    if not name:
        return None
    path = Path(name)
    if path.is_absolute():
        return path
    return Path(os.getenv("QSG_SHM_DIR", "/dev/shm")) / name


def precheck_cutover(conn: sqlite3.Connection) -> CutoverReport:
    state = runtime_state.get_runtime_state(conn)
    segment = state.active_score_segment
    path = _segment_path(segment)
    present = bool(path and path.exists())
    ready = bool(state.actual_release_id and state.state == runtime_state.STATE_RUNNING and present)

    blocking: list[str] = []
    if not state.actual_release_id:
        blocking.append("没有正式版本（actual_release_id 为空）")
    if state.state != runtime_state.STATE_RUNNING:
        blocking.append(f"运行状态为 {state.state}，不是 RUNNING")
    if not segment:
        blocking.append("没有正式分数段")
    elif not present:
        blocking.append(f"正式分数段文件不存在：{path}")
    if state.candidate_release_id:
        blocking.append("仍有候选版本在跑，先确认或取消")

    return CutoverReport(
        legacy_enabled=legacy_enabled(),
        new_chain_ready=ready,
        actual_release_id=state.actual_release_id,
        runtime_state=state.state,
        score_segment=segment,
        segment_present=present,
        blocking=blocking,
    )


def record_cutover(
    conn: sqlite3.Connection,
    *,
    actor: str,
    report: Optional[CutoverReport] = None,
) -> dict:
    """把预检结果写入审计（运维执行 env 变更前留痕）。"""
    report = report or precheck_cutover(conn)
    payload = audit.record_event(
        conn,
        action="scoring.cutover",
        actor=actor,
        target_type="runtime_state",
        target_id=report.actual_release_id,
        message="旧链路下线预检" if not report.can_disable_legacy else "可以下线旧链路",
        details=report.as_dict(),
    )
    return payload


__all__ = [
    "CutoverReport",
    "legacy_enabled",
    "runtime_mode",
    "precheck_cutover",
    "record_cutover",
]
