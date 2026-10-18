"""旧链路下线（P4-07）：预检 + 审计。

新链路（supervisor + Runner + 分数段）就绪后，把 FastAPI 进程内打分关掉：
设置 `QSG_SCORE_ENABLED=0` 并重启服务。本模块只负责**判定能否关**、
记录审计与给出可执行清单，不直接改 env、不 import 旧打分实现。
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
    """灰度模式：优先 `QSG_SCORING_RUNTIME`，否则由 `QSG_SCORE_ENABLED` 推导。

    - `runner`：只走 Runner 正式输出（旧链路必须关闭）；
    - `in_process`：仍由 FastAPI 进程内打分（双跑/回退期）。
    """
    mode = os.getenv("QSG_SCORING_RUNTIME", "").strip().lower()
    if mode in ("runner", "in_process"):
        return mode
    return "in_process" if legacy_enabled() else "runner"


def legacy_enabled() -> bool:
    """旧进程内打分是否仍开启（与 `signal_ingest.QSG_SCORE_ENABLED` 同一变量）。"""
    mode = os.getenv("QSG_SCORING_RUNTIME", "").strip().lower()
    if mode == "runner":
        return False
    if mode == "in_process":
        return True
    return os.getenv("QSG_SCORE_ENABLED", "1").strip().lower() in ("1", "true", "yes", "on")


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
                "设置 QSG_SCORE_ENABLED=0 并重启 FastAPI"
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
