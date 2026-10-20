"""multi-model Runner 进程入口：``python -m app.runner.multi_main``。

环境变量（与既有 runner/supervisor 生态对齐）：

- ``IMMUTABLE_DB``            不可变状态库（池 + registry 来源）
- ``QSG_SHM_DIR``             共享内存目录（默认 /dev/shm）
- ``QSG_FACTOR_SEGMENT``      因子段名/路径（默认 qsg_factors）
- ``QSG_SCORES_V2``           分数段 v2 名/路径（默认 qsg_scores_v2）
- ``QSG_MODELS_ROOT``         模型文件根目录（默认 service/models）
- ``QSG_MULTI_CAPACITY``      分数段槽位数（建段时用，默认 262144）
- ``QSG_MULTI_INTERVAL``      轮间隔秒（默认 5）
- ``QSG_SCORE_RELEASE_ID`` / ``QSG_SCORE_TASK_ID``  可选追踪字段

段不存在时由本进程创建（单实例假设：由 supervisor/部署保证只有一个 Runner）。
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import threading
from pathlib import Path

from ..scoring import multi_contracts as mc
from ..scoring.score_segment_v2 import SegmentV2Error, create_segment
from .multi import MultiRunner

logger = logging.getLogger("qsg.runner.multi_main")


def _resolve(source: str, shm_dir: Path) -> Path:
    candidate = Path(source)
    if candidate.is_absolute():
        return candidate
    return shm_dir / source


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    shm_dir = Path(os.getenv("QSG_SHM_DIR", "").strip() or "/dev/shm")
    immutable_db = Path(os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db"))
    factor_segment = _resolve(os.getenv("QSG_FACTOR_SEGMENT", "qsg_factors"), shm_dir)
    score_segment = _resolve(os.getenv("QSG_SCORES_V2", "qsg_scores_v2"), shm_dir)
    models_root = Path(os.getenv("QSG_MODELS_ROOT", "").strip() or mc.DEFAULT_MODELS_ROOT)
    capacity = int(os.getenv("QSG_MULTI_CAPACITY", str(mc.DEFAULT_V2_CAPACITY)))
    interval = float(os.getenv("QSG_MULTI_INTERVAL", str(mc.ROUND_INTERVAL_S)))

    if not immutable_db.is_file():
        logger.error("multi: 不可变状态库不存在：%s", immutable_db)
        return 2
    if not factor_segment.is_file():
        logger.warning("multi: 因子段尚未就绪（%s），启动后每轮重试", factor_segment)
    if not score_segment.is_file():
        try:
            create_segment(score_segment, capacity=capacity)
            logger.info("multi: 已创建分数段 v2：%s（%d 槽）", score_segment, capacity)
        except OSError as exc:
            logger.error("multi: 创建分数段失败：%s", exc)
            return 2

    runner = MultiRunner(
        immutable_db=immutable_db,
        factor_source=factor_segment,
        score_segment=score_segment,
        models_root=models_root,
        release_id=os.getenv("QSG_SCORE_RELEASE_ID", ""),
        task_id=os.getenv("QSG_SCORE_TASK_ID", ""),
        round_interval=interval,
    )

    stop = threading.Event()

    def _term(signum, _frame):  # pragma: no cover - 信号路径
        logger.info("multi: 收到信号 %s，退出", signum)
        stop.set()

    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    logger.info(
        "multi: 启动（db=%s factor=%s score=%s interval=%ss）",
        immutable_db, factor_segment, score_segment, interval,
    )
    try:
        runner.run_forever(stop=stop)
    except SegmentV2Error as exc:  # 段被外部破坏：退出由 supervisor 拉起重试
        logger.error("multi: 分数段不可恢复：%s", exc)
        return 3
    finally:
        runner.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
