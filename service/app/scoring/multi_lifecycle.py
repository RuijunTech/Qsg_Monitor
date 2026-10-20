"""多模型打分的 FastAPI 生命周期接入（§3.2 启动路径变更）。

- FastAPI 启动：启动 ``MultiConsumerRuntime``（读分数段 v2 → UPSERT 新表）；
- 旧 ``consumer_runtime`` / 正式链自动重建**不再启动**（D2：旧代码休眠，仅摘除
  启动路径；如需临时启用旧链路诊断，设 ``QSG_SCORING_LEGACY=1``）；
- 状态与告警聚合（D27）：消费循环状态 + Runner 状态文件（Runner 每轮写）。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Optional

from .multi_consumer import MultiConsumerRuntime, default_segment_path

logger = logging.getLogger(__name__)

_runtime: Optional[MultiConsumerRuntime] = None


def multi_scoring_enabled() -> bool:
    return os.getenv("QSG_MULTI_SCORE_ENABLED", "1") not in {"0", "false", "False", ""}


def startup_multi(immutable_db: str) -> MultiConsumerRuntime | None:
    global _runtime
    if not multi_scoring_enabled():
        logger.info("multi-score: QSG_MULTI_SCORE_ENABLED 关闭，跳过消费者启动")
        return None
    if _runtime is not None and _runtime.status.running:
        return _runtime
    runtime = MultiConsumerRuntime(immutable_db)
    runtime.start()
    _runtime = runtime
    logger.info(
        "multi-score: 消费者已启动（segment=%s db=%s）",
        runtime.segment_path, immutable_db,
    )
    return runtime


def shutdown_multi() -> None:
    global _runtime
    if _runtime is not None:
        _runtime.stop()
        _runtime = None
        logger.info("multi-score: 消费者已停止")


def consumer_runtime() -> Optional[MultiConsumerRuntime]:
    return _runtime


def _read_runner_status() -> dict:
    """Runner 每轮写的状态文件（<段名>.status.json）；缺失/损坏返回空。"""
    path = Path(str(default_segment_path()) + ".status.json")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _registry_snapshot(immutable_db: str) -> list[dict]:
    try:
        conn = sqlite3.connect(f"file:{immutable_db}?mode=ro", uri=True, timeout=5)
        try:
            rows = conn.execute(
                "SELECT model_id, model_version, enabled, display_name, admission_output "
                "FROM model_registry ORDER BY model_id"
            ).fetchall()
            return [
                {
                    "model_id": r[0], "model_version": r[1], "enabled": bool(r[2]),
                    "display_name": r[3], "admission_output": r[4],
                }
                for r in rows
            ]
        finally:
            conn.close()
    except sqlite3.Error:
        return []


def multi_score_status(immutable_db: str) -> dict:
    """`GET /admin/multi-score/status` 的载荷（D27）。"""
    runner = _read_runner_status()
    consumer = _runtime.status.as_dict() if _runtime is not None else {"running": False}
    return {
        "consumer": consumer,
        "runner": runner or {"available": False},
        "registry": _registry_snapshot(immutable_db),
        "segment": str(default_segment_path()),
        "updated_at": time.time(),
    }


def multi_score_ok(immutable_db: str) -> bool:
    """health 聚合布尔（D27）：消费者在跑，且 Runner 无"连续空轮"告警。"""
    if _runtime is None or not _runtime.status.running:
        return False
    runner = _read_runner_status()
    if not runner:
        return True  # 无 Runner 数据（未部署/非交易时段）不判死
    updated = runner.get("updated_at")
    if not isinstance(updated, (int, float)):
        return True
    if time.time() - float(updated) > 60.0:
        return True  # 状态过期（Runner 未运行）不判死；活跃时才看告警计数
    empty = runner.get("rounds_without_output", 0)
    return int(empty) < int(os.getenv("QSG_MULTI_EMPTY_ALARM", "3"))
