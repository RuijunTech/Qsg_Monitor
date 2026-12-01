"""分数共享内存段 v2（多模型多输出，D14）。

与 v1（``segments.py``，业务 key ``(trade_date, ts_code)``）不兼容：新段名、
新 magic，不留旧布局读兼容（旧链路已随多模型切换下线）。

布局（小端）：

```text
Header 64B
  0  magic        4s  "QSM2"
  4  version      u32 2
  8  header_size  u32 64
 12  frame_size   u32 336
 16  capacity     u32 槽数
 20  base_seq     u64 起始序号
 28  created_ms   u64
 36  reserved    28x

Frame 336B（槽位布局：每个 (trade_date, ts_code, model_id) 固定占一槽）
  0   seq           u64   槽位版本号（全局递增）
  8   flags         u32   bit0=1 有效
 12   output_count  u32   ≤ 8
 16   trade_date    u32   YYYYMMDD
 20   ts_code       16s
 36   model_id      24s
 60   model_version 24s
 84   input_ts      i64   epoch ms（因子快照时间）
 92   produced_at   i64   epoch ms（推理完成时间）
100   release_id    16s   UUID 字节；全 0 = 空（可选追踪字段）
116   task_id       16s   同上
132   outputs       8 × (16s name + f64 value)   未用槽 name 全 0
324   reserved     12x
```

读写纪律（与 v1 相同）：单写者；写者先写帧体、seq 单调递增；读者按每槽
seq 水位增量读取，重启时全表扫描追平（UPSERT 幂等，重复投递无害）。
"""

from __future__ import annotations

import mmap
import os
import struct
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator, Optional

from .multi_contracts import MAX_OUTPUTS_PER_MODEL

SCORE2_MAGIC = b"QSM2"
SCORE2_VERSION = 2
SCORE2_HEADER_SIZE = 64
SCORE2_FRAME_SIZE = 336

FLAG_VALID = 0x1

_HEADER = struct.Struct("<4sIIIIQQ28x")
_FIXED = struct.Struct("<QIII16s24s24sqq16s16s")
_OUTPUT = struct.Struct("<16sd")

assert _HEADER.size == SCORE2_HEADER_SIZE
assert _FIXED.size == 132
assert _FIXED.size + MAX_OUTPUTS_PER_MODEL * _OUTPUT.size + 12 == SCORE2_FRAME_SIZE


class SegmentV2Error(RuntimeError):
    """段不可用/表头非法/帧越界。"""


@dataclass(frozen=True)
class ScoreFrameV2:
    seq: int
    flags: int
    trade_date: int
    ts_code: str
    model_id: str
    model_version: str
    input_ts: int
    produced_at: int
    release_id: str
    task_id: str
    outputs: tuple[tuple[str, float], ...]

    @property
    def valid(self) -> bool:
        return bool(self.flags & FLAG_VALID)

    @property
    def key(self) -> tuple[int, str, str]:
        return (self.trade_date, self.ts_code, self.model_id)

    def as_dict(self) -> dict:
        return {
            "seq": self.seq,
            "trade_date": self.trade_date,
            "ts_code": self.ts_code,
            "model_id": self.model_id,
            "model_version": self.model_version,
            "input_ts": self.input_ts,
            "produced_at": self.produced_at,
            "release_id": self.release_id or None,
            "task_id": self.task_id or None,
            "outputs": dict(self.outputs),
        }


def encode_text(value: str, size: int) -> bytes:
    raw = value.encode("utf-8")
    if len(raw) >= size:
        raise SegmentV2Error(f"字段过长（{len(raw)} >= {size}）：{value!r}")
    return raw + b"\x00" * (size - len(raw))


def decode_text(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", "replace")


def _id_bytes(value: str) -> bytes:
    """UUID → 16B；空串 → 全 0（可空追踪字段，D13）。"""
    if not value:
        return b"\x00" * 16
    return uuid.UUID(value).bytes


def _id_str(raw: bytes) -> str:
    if not raw or raw == b"\x00" * 16:
        return ""
    try:
        return str(uuid.UUID(bytes=bytes(raw)))
    except ValueError:
        return ""


def frame_offset(index: int) -> int:
    return SCORE2_HEADER_SIZE + index * SCORE2_FRAME_SIZE


# ── 段头 ──────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Score2Header:
    capacity: int
    base_seq: int
    created_ms: int

    @property
    def size(self) -> int:
        return SCORE2_HEADER_SIZE + self.capacity * SCORE2_FRAME_SIZE


def pack_header(header: Score2Header) -> bytes:
    return _HEADER.pack(
        SCORE2_MAGIC, SCORE2_VERSION, SCORE2_HEADER_SIZE, SCORE2_FRAME_SIZE,
        header.capacity, header.base_seq, header.created_ms,
    )


def unpack_header(buffer: bytes) -> Score2Header:
    if len(buffer) < SCORE2_HEADER_SIZE:
        raise SegmentV2Error("段头被截断")
    magic, version, hsize, fsize, capacity, base_seq, created = _HEADER.unpack_from(buffer, 0)
    if magic != SCORE2_MAGIC:
        raise SegmentV2Error(f"magic 不匹配：{magic!r}（要求 QSM2）")
    if version != SCORE2_VERSION:
        raise SegmentV2Error(f"不支持的段版本：{version}")
    if hsize != SCORE2_HEADER_SIZE or fsize != SCORE2_FRAME_SIZE:
        raise SegmentV2Error(f"段头/帧大小不匹配：header={hsize} frame={fsize}")
    if capacity <= 0:
        raise SegmentV2Error(f"capacity 非法：{capacity}")
    return Score2Header(capacity=capacity, base_seq=base_seq, created_ms=created)


def create_segment(path: str | Path, *, capacity: int, base_seq: int = 1) -> Score2Header:
    """建段（写者/部署侧调用；段文件零填充，写帧时再落内容）。"""
    header = Score2Header(capacity=capacity, base_seq=base_seq, created_ms=int(time.time() * 1000))
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("wb") as fh:
        fh.write(pack_header(header))
        fh.truncate(header.size)
    return header


# ── 帧编解码 ──────────────────────────────────────────────────────────────────


def pack_frame(frame: ScoreFrameV2) -> bytes:
    outputs = frame.outputs[:MAX_OUTPUTS_PER_MODEL]
    parts = [
        _FIXED.pack(
            frame.seq, frame.flags, len(outputs), frame.trade_date,
            encode_text(frame.ts_code, 16),
            encode_text(frame.model_id, 24),
            encode_text(frame.model_version, 24),
            frame.input_ts, frame.produced_at,
            _id_bytes(frame.release_id), _id_bytes(frame.task_id),
        )
    ]
    for name, value in outputs:
        parts.append(_OUTPUT.pack(encode_text(name, 16), value))
    parts.append(b"\x00" * (SCORE2_FRAME_SIZE - _FIXED.size - len(outputs) * _OUTPUT.size))
    return b"".join(parts)


def unpack_frame(buffer: bytes | memoryview, offset: int = 0) -> Optional[ScoreFrameV2]:
    """解一帧；``flags`` 无效位或 seq=0 返回 None（空槽）。"""
    try:
        (seq, flags, count, trade_date, ts_code, model_id, model_version,
         input_ts, produced_at, release_id, task_id) = _FIXED.unpack_from(buffer, offset)
    except struct.error as exc:  # pragma: no cover - 段被外部截断
        raise SegmentV2Error(f"帧解码失败 @ {offset}：{exc}") from exc
    if seq == 0 or not (flags & FLAG_VALID):
        return None
    count = min(count, MAX_OUTPUTS_PER_MODEL)
    outputs: list[tuple[str, float]] = []
    base = offset + _FIXED.size
    for i in range(count):
        raw_name, value = _OUTPUT.unpack_from(buffer, base + i * _OUTPUT.size)
        name = decode_text(raw_name)
        if name:
            outputs.append((name, value))
    return ScoreFrameV2(
        seq=seq, flags=flags, trade_date=trade_date,
        ts_code=decode_text(ts_code), model_id=decode_text(model_id),
        model_version=decode_text(model_version),
        input_ts=input_ts, produced_at=produced_at,
        release_id=_id_str(release_id), task_id=_id_str(task_id),
        outputs=tuple(outputs),
    )


# ── 槽位定位 ──────────────────────────────────────────────────────────────────


def slot_index(trade_date: int, ts_code: str, model_id: str, capacity: int) -> int:
    """稳定槽位：blake2b(key) % capacity（写者单方决定即可，读者全表扫）。"""
    import hashlib

    digest = hashlib.blake2b(
        f"{trade_date}|{ts_code}|{model_id}".encode("utf-8"), digest_size=8
    ).digest()
    return int.from_bytes(digest, "little") % capacity


# ── 写者 ──────────────────────────────────────────────────────────────────────


class ScoreWriterV2:
    """单写者：同一 key 固定槽位、更新即覆盖（与 v1 槽位语义一致）。"""

    def __init__(self, path: str | Path, *, model_version: str = "",
                 release_id: str = "", task_id: str = "",
                 now_ms: Optional[Callable[[], int]] = None) -> None:
        self.path = Path(path)
        try:
            self._fh = self.path.open("r+b")
        except FileNotFoundError as exc:
            raise SegmentV2Error(f"分数段不存在：{self.path}") from exc
        self._size = os.fstat(self._fh.fileno()).st_size
        raw = self._fh.read(SCORE2_HEADER_SIZE)
        self.header = unpack_header(raw)
        if self.header.size > self._size:
            self._fh.close()
            raise SegmentV2Error(f"分数段被截断：{self._size} < {self.header.size}")
        self._mm = mmap.mmap(self._fh.fileno(), self.header.size)
        self._seq = self.header.base_seq - 1
        self._slots: dict[tuple[int, str, str], int] = {}
        self._latest: dict[tuple[int, str, str], ScoreFrameV2] = {}
        self._now_ms = now_ms or (lambda: int(time.time() * 1000))
        self._release_id = release_id
        self._task_id = task_id
        self.frames_written = 0

    def close(self) -> None:
        try:
            self._mm.close()
        finally:
            self._fh.close()

    def __enter__(self) -> "ScoreWriterV2":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _find_slot(self, key: tuple[int, str, str]) -> int:
        cached = self._slots.get(key)
        if cached is not None:
            return cached
        trade_date, ts_code, model_id = key
        start = slot_index(trade_date, ts_code, model_id, self.header.capacity)
        for probe in range(min(512, self.header.capacity)):
            index = (start + probe) % self.header.capacity
            offset = frame_offset(index)
            existing = unpack_frame(self._mm, offset)
            if existing is None or existing.key == key:
                self._slots[key] = index
                return index
        raise SegmentV2Error("段槽位耗尽（线性探测 512 次未命中）")

    def append(self, *, trade_date: int, ts_code: str, model_id: str,
               model_version: str, outputs: tuple[tuple[str, float], ...],
               input_ts: int = 0, produced_at: Optional[int] = None) -> ScoreFrameV2:
        # 框架级防御（非有限值拒绝）：NaN 落 SQLite 会变 NULL、Inf 会绕过看板
        # 准入门槛（seal_prob < 阈值 对 Inf 恒假）——两个都比“缺一条分”难排查得多。
        import math as _math
        for name, value in outputs:
            if not _math.isfinite(value):
                raise SegmentV2Error(
                    f"非有限输出值：model={model_id} {ts_code} {name}={value!r}（拒绝写入）")
        self._seq += 1
        frame = ScoreFrameV2(
            seq=self._seq, flags=FLAG_VALID, trade_date=trade_date, ts_code=ts_code,
            model_id=model_id, model_version=model_version,
            input_ts=input_ts,
            produced_at=produced_at if produced_at is not None else self._now_ms(),
            release_id=self._release_id, task_id=self._task_id, outputs=outputs,
        )
        self._write(frame)
        return frame

    def _write(self, frame: ScoreFrameV2) -> None:
        offset = frame_offset(self._find_slot(frame.key))
        self._mm[offset : offset + SCORE2_FRAME_SIZE] = pack_frame(frame)
        self._latest[frame.key] = frame
        self.frames_written += 1

    def touch(self) -> None:
        """mmap 写不更新 mtime；显式 touch 让"段新鲜度"观测可信。"""
        os.utime(self.path, None)

    def resend(self) -> int:
        """全量重发（内容不变重写一遍；消费者重启追平 + mtime 保活）。"""
        count = 0
        for frame in list(self._latest.values()):
            offset = frame_offset(self._slots[frame.key])
            self._mm[offset : offset + SCORE2_FRAME_SIZE] = pack_frame(frame)
            count += 1
        if count:
            self.touch()
        return count


# ── 读者 ──────────────────────────────────────────────────────────────────────


class ScoreReaderV2:
    """消费者视角：全表扫描 + 每槽 seq 水位增量 poll（numpy 快路径可选）。"""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        try:
            self._fh = self.path.open("rb")
        except FileNotFoundError as exc:
            raise SegmentV2Error(f"分数段不存在：{self.path}") from exc
        self._size = os.fstat(self._fh.fileno()).st_size
        try:
            self.header = unpack_header(self._fh.read(SCORE2_HEADER_SIZE))
        except SegmentV2Error as exc:
            self._fh.close()
            raise SegmentV2Error(f"分数段头非法：{exc}") from exc
        if self.header.size > self._size:
            self._fh.close()
            raise SegmentV2Error(f"分数段被截断：{self._size} < {self.header.size}")
        self._mm = mmap.mmap(self._fh.fileno(), self.header.size, access=mmap.ACCESS_READ)
        # 每槽已见 seq：0 = 从未见过（首扫全收，等价重启追平）。
        self._seen_seq: dict[int, int] = {}

    def close(self) -> None:
        self._mm.close()
        self._fh.close()

    def __enter__(self) -> "ScoreReaderV2":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _iter_changed(self) -> Iterator[tuple[int, int]]:
        """产出 (slot_index, seq)：本槽 seq 与水位**不同**且非 0（含回退=写端重启）。"""
        try:
            import numpy as np
        except ImportError:  # pragma: no cover - 纯 python 兜底
            np = None
        capacity = self.header.capacity
        if np is not None:
            # 帧定长 336B、seq 在帧首：带 stride 的零拷贝视图，一次比较整列。
            view = np.ndarray(
                shape=(capacity,), dtype="<u8", buffer=self._mm,
                offset=SCORE2_HEADER_SIZE, strides=(SCORE2_FRAME_SIZE,),
            )
            for index in np.nonzero(view)[0]:
                seq = int(view[index])
                # `!=` 而非 `>`：写端（Runner）重启后 `ScoreWriterV2._seq` 从 0
                # 重新计数，新帧的 seq 会**小于**读者记下的水位；用 `>` 会把
                # 它们全部当成"旧帧"永远看不到（实测：段里每 5s 在更新，库里
                # 一行不动、无任何报错）。seq 回退即视为写端重启，照收。
                if seq and seq != self._seen_seq.get(int(index), 0):
                    yield int(index), seq
            return
        unpack = struct.Struct("<Q").unpack_from
        for index in range(capacity):
            seq = unpack(self._mm, frame_offset(index))[0]
            if seq and seq != self._seen_seq.get(index, 0):
                yield index, seq

    def poll(self) -> list[ScoreFrameV2]:
        """返回自上次调用以来变过的帧（含首次全量）。"""
        frames: list[ScoreFrameV2] = []
        for index, seq in self._iter_changed():
            frame = unpack_frame(self._mm, frame_offset(index))
            self._seen_seq[index] = seq
            if frame is not None:
                frames.append(frame)
        return frames

    def snapshot(self) -> list[ScoreFrameV2]:
        """全表最新帧（无论水位）。"""
        frames: list[ScoreFrameV2] = []
        for index, _seq in self._iter_changed():
            frame = unpack_frame(self._mm, frame_offset(index))
            if frame is not None:
                frames.append(frame)
        return frames
