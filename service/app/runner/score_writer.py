"""分数段写入（P3-08）：单写者 + 两种落位方式 + 每 5s 全量重发。

- 槽位布局（当前）：`slot = hash(ts_code) % capacity`，冲突线性探测；同一个
  `(trade_date, ts_code)` 永远落在同一个槽位，更新即覆盖该槽位。段大小恒定，
  **永不轮转**（`rotation_needed()` 恒 False），读者扫全表得到最新值。
- 追加布局（历史）：`seq` 单调递增，帧写在自己 `(seq-base_seq) % capacity` 的
  位置，写满回绕；由 supervisor 按 80% 容量换新段。

每 `SCORE_RESEND_INTERVAL_S` 秒把当前全量结果重写一遍，便于读者重启后追平。
"""

from __future__ import annotations

import mmap
import os
import struct
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from ..scoring import segments
from ..scoring.contracts import SCORE_RESEND_INTERVAL_S

# mmap 写入不会更新段文件的 mtime（只有内核回写脏页时才动），而控制面的
# "段新鲜度"用 mtime 近似。写者按此间隔显式 touch 一次，让观测值可信。
MTIME_TOUCH_INTERVAL_S = 0.5

# 槽位布局下线性探测的上限：容量足够大（65536 槽 vs 几千只股票），冲突极少；
# 上限只是防止段被写满后死循环。
SLOT_PROBE_LIMIT = 512

_SEQ = struct.Struct("<Q")


class ScoreWriterError(RuntimeError):
    """段不可用/参数非法。"""


@dataclass
class ScoreWriterStats:
    frames_written: int = 0
    resends: int = 0
    last_seq: int = 0


def resolve_score_path(path: str | Path) -> Path:
    """段名/绝对路径均可（Chain 配置里存的是段名）。"""
    import os

    candidate = Path(path)
    if candidate.is_absolute() or candidate.exists():
        return candidate
    root = os.getenv("QSG_SHM_DIR", "").strip() or "/dev/shm"
    return Path(root) / str(candidate).lstrip("/")


class ScoreWriter:
    def __init__(
        self,
        path: str | Path,
        *,
        release_id: str,
        task_id: str,
        strategy_id: str = "limit_up",
        clock: Callable[[], float] = time.monotonic,
        now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
        resend_interval: float = SCORE_RESEND_INTERVAL_S,
    ) -> None:
        self.path = resolve_score_path(path)
        try:
            self._fh = self.path.open("r+b")
        except FileNotFoundError as exc:
            raise ScoreWriterError(f"分数段不存在：{self.path}") from exc
        self._size = os.fstat(self._fh.fileno()).st_size
        header = segments.unpack_header(self._fh.read(segments.SCORE_HEADER_SIZE))
        if header.size > self._size:
            self._fh.close()
            raise ScoreWriterError(f"分数段被截断：{self._size} < {header.size}")
        self.header = header
        self.release_id = release_id
        self.task_id = task_id
        self.strategy_id = strategy_id
        self._clock = clock
        self._now_ms = now_ms
        self._resend_interval = resend_interval
        self._mm = mmap.mmap(self._fh.fileno(), header.size)
        # 续写而不是从 base_seq 重来：Runner 重启（段未换）时，若 seq 退回 1，
        # 消费者的水位会把新帧当成旧帧丢掉（槽位布局下会停更整个段周期）。
        self._seq = max(header.base_seq - 1, self._max_seq())
        self._latest: dict[tuple[int, str], segments.ScoreFrame] = {}
        # 槽位缓存：(trade_date, ts_code) → (slot_index, 本写者写在该槽的 seq)。
        # 槽位布局下同一个 key 永远落同一格，只要该格 seq 仍是我们写的那个就无需
        # 再扫/再解码（5000 行/轮，每行一次探测就是热路径）。
        self._slots: dict[tuple[int, str], tuple[int, int]] = {}
        # 恒定不变的帧字段：预编码，避免每帧两次 uuid.UUID 解析。
        self._release_bytes = segments.uuid_bytes(release_id)
        self._task_bytes = segments.uuid_bytes(task_id)
        self._strategy_bytes = segments.encode_text(strategy_id, 24)
        self._last_resend = self._clock()
        self._last_touch = self._clock()
        self.stats = ScoreWriterStats(last_seq=self._seq)

    def _max_seq(self) -> int:
        """段里已有的最大 seq（只看每槽版本号，不解 payload）。"""
        highest = 0
        for index in range(self.header.capacity):
            try:
                seq = _SEQ.unpack_from(self._mm, segments.frame_offset(index))[0]
            except struct.error:  # pragma: no cover - 段被外部截断
                break
            if seq > highest:
                highest = seq
        return highest

    # ---- 写入 ----

    def append(
        self,
        *,
        trade_date: int,
        ts_code: str,
        score: float,
        seal_prob: float = 0.0,
        input_ts: int = 0,
        produced_at: Optional[int] = None,
        flags: int = 1,
    ) -> segments.ScoreFrame:
        self._seq += 1
        frame = segments.ScoreFrame(
            seq=self._seq,
            flags=flags,
            trade_date=trade_date,
            ts_code=ts_code,
            score=score,
            seal_prob=seal_prob,
            input_ts=input_ts,
            produced_at=produced_at if produced_at is not None else self._now_ms(),
            release_id=self.release_id,
            task_id=self.task_id,
            strategy_id=self.strategy_id,
        )
        self._write(frame)
        self._latest[(trade_date, ts_code)] = frame
        self._touch()
        self.stats.frames_written += 1
        self.stats.last_seq = self._seq
        return frame

    def append_many(self, rows: list[dict]) -> list[segments.ScoreFrame]:
        """一次写入一轮结果。

        语义与对每行调一次 `append()` 完全一致（同 seq 递增、同 seqlock 写、
        `_latest` 同祥更新），只是把恒定字段预编码并把 mtime touch 提一次。
        """
        frames: list[segments.ScoreFrame] = []
        if not rows:
            return frames
        for row in rows:
            produced_at = row.get("produced_at")
            if produced_at is None:
                produced_at = self._now_ms()
            self._seq += 1
            frame = segments.ScoreFrame(
                seq=self._seq,
                flags=row.get("flags", 1),
                trade_date=row["trade_date"],
                ts_code=row["ts_code"],
                score=row["score"],
                seal_prob=row.get("seal_prob", 0.0),
                input_ts=row.get("input_ts", 0),
                produced_at=produced_at,
                release_id=self.release_id,
                task_id=self.task_id,
                strategy_id=self.strategy_id,
            )
            self._write(frame)
            self._latest[(frame.trade_date, frame.ts_code)] = frame
            frames.append(frame)
        self._touch()
        self.stats.frames_written += len(frames)
        self.stats.last_seq = self._seq
        return frames

    def extend(self, rows: list[dict]) -> list[segments.ScoreFrame]:
        return self.append_many(rows)

    def _write(self, frame: segments.ScoreFrame) -> None:
        if self.header.slot_layout:
            self._write_slot(frame)
        else:
            self._write_append(frame)

    def _pack(self, frame: segments.ScoreFrame) -> bytes:
        return segments.pack_frame_cached(
            frame,
            release=self._release_bytes,
            task=self._task_bytes,
            strategy=self._strategy_bytes,
        )

    def _write_append(self, frame: segments.ScoreFrame) -> None:
        index = (frame.seq - self.header.base_seq) % self.header.capacity
        offset = segments.frame_offset(index)
        self._mm[offset : offset + segments.SCORE_FRAME_SIZE] = self._pack(frame)

    def _write_slot(self, frame: segments.ScoreFrame) -> None:
        index = self._locate_slot(frame)
        offset = segments.frame_offset(index)
        raw = self._pack(frame)
        # seqlock：先把槽位版本清零（读者视为空槽），写 payload，最后写 seq。
        # x86 TSO 下读者看到非零 seq 时 payload 已写完；半写的槽位会被跳过。
        self._mm[offset : offset + _SEQ.size] = b"\x00" * _SEQ.size
        self._mm[offset + _SEQ.size : offset + segments.SCORE_FRAME_SIZE] = raw[_SEQ.size :]
        self._mm[offset : offset + _SEQ.size] = raw[:_SEQ.size]
        self._slots[(frame.trade_date, frame.ts_code)] = (index, frame.seq)

    def _locate_slot(self, frame: segments.ScoreFrame) -> int:
        """找到该 key 的槽位：同 key 原地覆盖，空槽/旧交易日槽可占用，否则线性探测。"""
        key = (frame.trade_date, frame.ts_code)
        cached = self._slots.get(key)
        if cached is not None:
            index, written_seq = cached
            try:
                seq = _SEQ.unpack_from(self._mm, segments.frame_offset(index))[0]
            except struct.error:  # pragma: no cover - 段被外部截断
                seq = 0
            if seq == written_seq:  # 本写者最后写的那帧还在，槽位就是它
                return index
            self._slots.pop(key, None)
        capacity = self.header.capacity
        start = segments.slot_index(frame.ts_code, capacity)
        for step in range(min(capacity, SLOT_PROBE_LIMIT)):
            index = (start + step) % capacity
            offset = segments.frame_offset(index)
            try:
                seq, trade_date, ts_code = segments.peek_frame_key(self._mm, offset)
            except segments.SegmentFormatError:
                return index
            if seq == 0:
                return index
            if ts_code == frame.ts_code and trade_date == frame.trade_date:
                return index
            if trade_date != frame.trade_date:
                # 旧交易日的槽位不再需要，直接复用（不再为跨日新增容量）。
                return index
        raise ScoreWriterError(
            f"分数段槽位已满（capacity={capacity}，探测 {SLOT_PROBE_LIMIT} 格）"
        )

    def touch(self) -> None:
        """只把段 mtime 推到当前时刻（本轮输入未变、无需重写分数时用）。"""
        self._touch()

    def _touch(self) -> None:
        """把 mtime 推到当前时刻，让"段新鲜度"不再依赖内核回写节奏。"""
        now = self._clock()
        if now - self._last_touch < MTIME_TOUCH_INTERVAL_S:
            return
        self._last_touch = now
        try:
            os.utime(self._fh.fileno(), None)
        except OSError:  # 只影响观测，不影响数据
            pass

    # ---- 重发 ----

    def maybe_resend(self) -> int:
        now = self._clock()
        if now - self._last_resend < self._resend_interval:
            return 0
        self._last_resend = now
        count = 0
        for frame in list(self._latest.values()):
            self._seq += 1
            resent = segments.ScoreFrame(
                **{**frame.__dict__, "seq": self._seq, "produced_at": self._now_ms()}
            )
            self._write(resent)
            self._latest[(resent.trade_date, resent.ts_code)] = resent
            count += 1
        self._touch()
        self.stats.resends += 1
        self.stats.last_seq = self._seq
        return count

    def latest(self) -> list[segments.ScoreFrame]:
        return sorted(self._latest.values(), key=lambda f: f.seq)

    @property
    def fill_ratio(self) -> float:
        """槽位布局：占用槽位 / 容量；追加布局：已写帧数 / 容量。"""
        if self.header.slot_layout:
            return min(1.0, len(self._latest) / max(1, self.header.capacity))
        return self.stats.frames_written / max(1, self.header.capacity)

    def rotation_needed(self, ratio: float = 0.8) -> bool:
        """槽位布局不会回绕，因此永不轮转；追加布局才需要 80% 切段。"""
        if self.header.slot_layout:
            return False
        return self.fill_ratio >= ratio

    def close(self) -> None:
        if getattr(self, "_mm", None) is not None:
            self._mm.flush()
            self._mm.close()
            self._mm = None
        if not self._fh.closed:
            self._fh.close()

    def __enter__(self) -> "ScoreWriter":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
