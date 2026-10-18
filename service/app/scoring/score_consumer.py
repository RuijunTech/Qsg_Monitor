"""正式分数消费（P4-02）：共享内存 → `strategy_score`。

D5：消费者用帧内 `release_id` 与内存中的 `actual_release_id` 判段，不轮询 SQLite、
不解析段头。切换时由激活事务把新的 `actual_release_id`/`activation_seq` 推给消费者
（同一进程内直接更新对象即可），因此不会把候选帧写进正式表。

写库语义：同一 `(trade_date, ts_code, strategy_id)` 只留最新；每 5s 全量重发是写端
行为，消费者按 `seq` 位点增量读取，重发帧会被 `seq <= last_seq` 过滤掉。
"""

from __future__ import annotations

import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional, Sequence
from zoneinfo import ZoneInfo

from . import segments
from .score_reader import ScoreSegmentReader, ScoreReaderError

CST = ZoneInfo("Asia/Shanghai")


def _uuid_str(raw: bytes | str) -> Optional[str]:
    try:
        if isinstance(raw, str):
            return str(uuid.UUID(raw))
        return str(uuid.UUID(bytes=raw))
    except (ValueError, TypeError, AttributeError):
        return None


@dataclass
class ConsumeReport:
    read: int = 0
    written: int = 0
    release_mismatch: int = 0
    overrun: bool = False
    skipped: int = 0

    def as_dict(self) -> dict:
        return {
            "read": self.read,
            "written": self.written,
            "release_mismatch": self.release_mismatch,
            "overrun": self.overrun,
            "skipped": self.skipped,
        }


class StrategyScoreWriter:
    """把分数帧 upsert 到不可变库 `strategy_score`（带来源列，P4-03）。"""

    def __init__(self, db_path: str | Path, *, strategy_id: str = "limit_up") -> None:
        self.db_path = Path(db_path)
        self.strategy_id = strategy_id

    def _connect(self) -> sqlite3.Connection:
        if not self.db_path.is_file():
            raise FileNotFoundError(f"状态库不存在：{self.db_path}")
        conn = sqlite3.connect(self.db_path, timeout=30)
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def upsert_frames(
        self,
        frames: Sequence[segments.ScoreFrame],
        *,
        release_id: Optional[str],
        task_id: Optional[str],
        activation_seq: int,
    ) -> int:
        if not frames:
            return 0
        now = datetime.now(CST).isoformat(timespec="seconds")
        rows = [
            (
                str(frame.trade_date),
                frame.ts_code,
                self.strategy_id,
                float(frame.score),
                float(frame.seal_prob),
                now,
                release_id,
                task_id,
                int(activation_seq),
            )
            for frame in frames
        ]
        conn = self._connect()
        try:
            conn.executemany(
                "INSERT INTO strategy_score "
                "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at, "
                " release_id, task_id, activation_seq) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(trade_date, ts_code, strategy_id) DO UPDATE SET "
                "score=excluded.score, seal_prob=excluded.seal_prob, "
                "updated_at=excluded.updated_at, release_id=excluded.release_id, "
                "task_id=excluded.task_id, activation_seq=excluded.activation_seq",
                rows,
            )
            conn.commit()
        finally:
            conn.close()
        return len(rows)


class ScoreConsumer:
    """单个正式分数段的消费者；轮询由调用方调度（1~2s 一次）。"""

    def __init__(
        self,
        reader: ScoreSegmentReader,
        writer: StrategyScoreWriter,
        *,
        actual_release_id: Optional[str],
        task_id: Optional[str] = None,
        activation_seq: int = 0,
    ) -> None:
        self.reader = reader
        self.writer = writer
        self.actual_release_id = actual_release_id
        self.task_id = task_id
        self.activation_seq = activation_seq

    def set_actual_release(
        self,
        release_id: str,
        *,
        task_id: Optional[str],
        activation_seq: int,
    ) -> None:
        """激活事务提交后调用（D5：只改内存，不读库）。"""
        self.actual_release_id = release_id
        self.task_id = task_id
        self.activation_seq = activation_seq

    def consume(self) -> ConsumeReport:
        if self.actual_release_id is None:
            return ConsumeReport()
        result = self.reader.poll()
        report = ConsumeReport(
            read=len(result.frames), overrun=result.overrun, skipped=result.skipped
        )
        latest: dict[tuple[int, str], segments.ScoreFrame] = {}
        for frame in result.frames:
            if _uuid_str(frame.release_id) != self.actual_release_id:
                report.release_mismatch += 1
                continue
            key = (frame.trade_date, frame.ts_code)
            if key not in latest or frame.seq > latest[key].seq:
                latest[key] = frame
        frames = sorted(latest.values(), key=lambda f: f.seq)
        report.written = self.writer.upsert_frames(
            frames,
            release_id=self.actual_release_id,
            task_id=self.task_id,
            activation_seq=self.activation_seq,
        )
        return report

    def close(self) -> None:
        self.reader.close()


def open_consumer(
    segment_path: str | Path,
    db_path: str | Path,
    *,
    actual_release_id: str,
    task_id: Optional[str] = None,
    activation_seq: int = 0,
    strategy_id: str = "limit_up",
) -> ScoreConsumer:
    return ScoreConsumer(
        ScoreSegmentReader(segment_path),
        StrategyScoreWriter(db_path, strategy_id=strategy_id),
        actual_release_id=actual_release_id,
        task_id=task_id,
        activation_seq=activation_seq,
    )
