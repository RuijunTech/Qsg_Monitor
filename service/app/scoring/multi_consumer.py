"""多模型分数消费：分数段 v2 → ``model_score_latest`` UPSERT（D13）。

单写者；每槽 seq 水位增量读取（重启 = 全表扫描追平，UPSERT 幂等）。
UPSERT 带 ``produced_at`` 新者胜保护（乱序 / 回放旧帧不回退）。
"""

from __future__ import annotations

import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from .score_segment_v2 import ScoreReaderV2, ScoreFrameV2, SegmentV2Error

logger = logging.getLogger(__name__)

CST = ZoneInfo("Asia/Shanghai")


def default_segment_path() -> Path:
    shm_dir = Path(os.getenv("QSG_SHM_DIR", "").strip() or "/dev/shm")
    name = os.getenv("QSG_SCORES_V2", "qsg_scores_v2")
    return name if Path(name).is_absolute() else shm_dir / name


class ModelScoreWriter:
    """UPSERT 一批 v2 帧（outputs 展开成行，produced_at 新者胜，D13）。"""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        if not self.db_path.is_file():
            raise FileNotFoundError(f"不可变状态库不存在：{self.db_path}")
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def upsert_frames(self, frames: list[ScoreFrameV2]) -> int:
        if not frames:
            return 0
        now = datetime.now(CST).isoformat(timespec="seconds")
        rows = []
        for frame in frames:
            for name, value in frame.outputs:
                rows.append(
                    (
                        str(frame.trade_date), frame.ts_code, frame.model_id, name,
                        frame.model_version, float(value),
                        float(frame.input_ts) / 1000.0, float(frame.produced_at) / 1000.0,
                        now, frame.release_id or None, frame.task_id or None,
                    )
                )
        conn = self._connect()
        try:
            conn.executemany(
                "INSERT INTO model_score_latest "
                "(trade_date, ts_code, model_id, output_name, model_version, value, "
                " input_ts, produced_at, updated_at, release_id, task_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(trade_date, ts_code, model_id, output_name) DO UPDATE SET "
                "model_version=excluded.model_version, value=excluded.value, "
                "input_ts=excluded.input_ts, produced_at=excluded.produced_at, "
                "updated_at=excluded.updated_at, release_id=excluded.release_id, "
                "task_id=excluded.task_id "
                "WHERE excluded.produced_at >= model_score_latest.produced_at",
                rows,
            )
            conn.commit()
            return len(rows)
        finally:
            conn.close()


@dataclass
class MultiConsumerStatus:
    running: bool = False
    segment: Optional[str] = None
    db_path: Optional[str] = None
    read: int = 0
    written: int = 0
    rounds: int = 0
    last_write_at: Optional[float] = None
    last_error: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "running": self.running,
            "segment": self.segment,
            "db_path": self.db_path,
            "read": self.read,
            "written": self.written,
            "rounds": self.rounds,
            "last_write_at": self.last_write_at,
            "last_error": self.last_error,
        }


class MultiConsumerRuntime:
    """常驻消费循环：段出现 → poll → UPSERT；异常只记不退出（§7）。"""

    def __init__(
        self,
        db_path: str | Path,
        *,
        segment_path: str | Path | None = None,
        poll_interval: float = 1.0,
        now: Optional[object] = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.segment_path = Path(segment_path) if segment_path else default_segment_path()
        self.poll_interval = poll_interval
        self.status = MultiConsumerStatus(
            running=False, segment=str(self.segment_path), db_path=str(self.db_path)
        )
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._now = now if callable(now) else time.time

    # ── 生命周期 ─────────────────────────────────────────────────────────

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="qsg-multi-consumer", daemon=True
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None
        self.status.running = False

    def _loop(self) -> None:
        self.status.running = True
        reader: Optional[ScoreReaderV2] = None
        writer = ModelScoreWriter(self.db_path)
        while not self._stop.is_set():
            try:
                if reader is None:
                    reader = ScoreReaderV2(self.segment_path)
                frames = reader.poll()
                written = writer.upsert_frames(frames)
                self.status.read += len(frames)
                self.status.written += written
                self.status.rounds += 1
                if frames:
                    self.status.last_write_at = self._now()
                    self.status.last_error = None
            except (SegmentV2Error, FileNotFoundError) as exc:
                # 段尚未创建 / 被换：等下一轮重开（Runner 负责建段）。
                if reader is not None:
                    reader.close()
                    reader = None
                self.status.last_error = str(exc)
            except sqlite3.Error as exc:
                self.status.last_error = f"db: {exc}"
                logger.warning("multi-consumer: 落库失败：%s", exc)
            except Exception as exc:  # noqa: BLE001
                self.status.last_error = f"{type(exc).__name__}: {exc}"
                logger.exception("multi-consumer: 轮异常")
            finally:
                self._stop.wait(self.poll_interval)
        if reader is not None:
            reader.close()
