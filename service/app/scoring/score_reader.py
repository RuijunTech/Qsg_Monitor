"""分数段读取（P4-01）：消费者视角的容错读取（兼容两种段布局）。

- 槽位布局（当前）：扫全表，每个 `(trade_date, ts_code)` 只有一个槽位，取到的
  就是最新值；`poll()` 用每个 key 的 `seq` 水位返回“本轮变过的帧”，没有回绕，
  所以不存在 `overrun`。
- 追加布局（历史）：帧按 `seq` 顺序落位；消费者记 `last_seq`，只处理
  `seq > last_seq` 的帧；若写得太快导致旧帧被覆盖，看到 `seq` 跳变就以
  `overrun` 标记（不崩，靠写端 5s 全量重发兜底）。
"""

from __future__ import annotations

import mmap
import os
import struct
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from . import segments

_SEQ_FIELD = struct.Struct("<Q")


class ScoreReaderError(RuntimeError):
    """段不可用/表头非法。"""


@dataclass
class ReadResult:
    frames: list[segments.ScoreFrame] = field(default_factory=list)
    last_seq: int = 0
    overrun: bool = False
    skipped: int = 0


class ScoreSegmentReader:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        try:
            self._fh = self.path.open("rb")
        except FileNotFoundError as exc:
            raise ScoreReaderError(f"分数段不存在：{self.path}") from exc
        self._size = os.fstat(self._fh.fileno()).st_size
        try:
            header = segments.unpack_header(self._fh.read(segments.SCORE_HEADER_SIZE))
        except segments.SegmentFormatError as exc:
            self._fh.close()
            raise ScoreReaderError(f"分数段头非法：{exc}") from exc
        if header.size > self._size:
            self._fh.close()
            raise ScoreReaderError(f"分数段被截断：{self._size} < {header.size}")
        self.header = header
        self._mm = mmap.mmap(self._fh.fileno(), header.size, access=mmap.ACCESS_READ)
        self.last_seq = header.base_seq - 1
        # 槽位布局下的“每个 key 已见过的 seq”，用于 poll() 增量语义。
        self._last_by_key: dict[tuple[int, str], int] = {}

    def _frame_at(self, index: int) -> Optional[segments.ScoreFrame]:
        offset = segments.frame_offset(index)
        # 快路径：先看槽位版本（seq），空槽不解 128B、也不解 UUID。
        if _SEQ_FIELD.unpack_from(self._mm, offset)[0] == 0:
            return None
        try:
            frame = segments.unpack_frame(self._mm, offset)
        except segments.SegmentFormatError:
            return None
        if frame.seq <= 0 or not frame.ts_code:
            return None
        return frame

    def all_frames(self) -> list[segments.ScoreFrame]:
        frames = [f for f in (self._frame_at(i) for i in range(self.header.capacity)) if f]
        return sorted(frames, key=lambda f: f.seq)

    def poll(self) -> ReadResult:
        """返回“上次 poll 之后变过的帧”并推进位点。"""
        if self.header.slot_layout:
            return self._poll_slots()
        frames = [f for f in self.all_frames() if f.seq > self.last_seq]
        result = ReadResult(last_seq=self.last_seq)
        if not frames:
            return result
        expected = self.last_seq + 1
        if frames[0].seq > expected:
            result.overrun = True
            result.skipped = frames[0].seq - expected
        self.last_seq = frames[-1].seq
        result.last_seq = self.last_seq
        result.frames = frames
        return result

    def _poll_slots(self) -> ReadResult:
        # 扫全表（65536 × 128B ≈ 8MB，一次几百微秒），按每个 key 的 seq 水位返回变更。
        changed = [
            frame
            for frame in self.all_frames()
            if frame.seq > self._last_by_key.get(frame.key, 0)
        ]
        for frame in changed:
            self._last_by_key[frame.key] = frame.seq
        result = ReadResult(last_seq=self.last_seq)
        if not changed:
            return result
        self.last_seq = max(self.last_seq, max(f.seq for f in changed))
        result.last_seq = self.last_seq
        result.frames = changed
        return result

    def snapshot(self) -> list[segments.ScoreFrame]:
        """当前全表最新值（每只股票一条），不含“本轮是否变化”语义。"""
        return list(self.latest_by_key().values())

    def mark_seen_through(self, seq: int) -> None:
        """把位点推到 `seq`（重启后从 `score_consumer_state` 恢复时用）。

        槽位布局没有全局游标，必须把“`seq <= 位点` 的 key”都标成已读，
        否则重启会把整张表再读一遍。
        """
        if seq <= 0:
            return
        if self.header.slot_layout:
            for frame in self.all_frames():
                if frame.seq <= seq:
                    self._last_by_key[frame.key] = max(
                        self._last_by_key.get(frame.key, 0), frame.seq
                    )
        self.last_seq = max(self.last_seq, seq)

    def latest_by_key(self) -> dict[tuple[int, str], segments.ScoreFrame]:
        latest: "OrderedDict[tuple[int, str], segments.ScoreFrame]" = OrderedDict()
        for frame in self.all_frames():
            latest[(frame.trade_date, frame.ts_code)] = frame
        return dict(latest)

    def close(self) -> None:
        if getattr(self, "_mm", None) is not None:
            self._mm.close()
            self._mm = None
        if not self._fh.closed:
            self._fh.close()

    def __enter__(self) -> "ScoreSegmentReader":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
