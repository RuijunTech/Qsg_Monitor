"""分数共享内存段二进制布局（P3-02 定义，P3-08 写、P4-01 读共用）。

段有两种布局，由段头 `layout` 字段区分：

- `SCORE_LAYOUT_APPEND`（历史，0）：追加帧。写者按
  `(seq - base_seq) % capacity` 落位，写满回绕覆盖最老帧，靠 80% 换新段 + 5s
  全量重发兜底。
- `SCORE_LAYOUT_SLOT`（当前，1）：按槽位写。每个 `(trade_date, ts_code)` 固定占
  一个槽位（开放寻址），更新就覆盖该槽位；段容量只决定能装多少只股票，**永不
  回绕、永不轮转**。消费者扫全表取每个 key 的最新值。

布局只影响“帧放在哪个偏移”，128B 帧的内容两种布局完全一致。

```text
Header（64B，小端）
  0  magic       4s   "QSGS" (0x51475353)
  4  version     u32  1
  8  header_size u32  64
 12  frame_size  u32  128
 16  capacity    u32  可写帧数
 20  base_seq    u64  本段第一帧的 seq
 28  release_id  16s  UUID 原始字节
 44  created_ms  u64  创建时间（epoch ms）
 52  layout       u32  0=追加帧，1=按槽位写
 56  reserved     8x

Frame（128B，小端）
  0  seq          u64
  8  flags        u32  bit0=1 表示有效；其余保留
 12  trade_date   u32  YYYYMMDD
 16  ts_code      16s  "000001.SZ" + NUL 填充
 32  score        f32
 36  seal_prob    f32
 40  input_ts     q    输入行情时间（epoch ms）
 48  produced_at  q    产出时间（epoch ms）
 56  release_id   16s
 72  task_id      16s
 88  strategy_id  24s
112  reserved     16x
```

`seq` 在两种布局下都是全局递增的写入序号：追加布局里它是位置游标，槽位布局里它
是每个槽位的版本号（用于“这一格有没有更新过”与顺序恢复）。
"""

from __future__ import annotations

import struct
import time
import uuid
from dataclasses import dataclass
from typing import Optional

SCORE_MAGIC = b"QSGS"
SCORE_MAGIC_INT = 0x51475353
SCORE_VERSION = 1
SCORE_HEADER_SIZE = 64
SCORE_FRAME_SIZE = 128
SCORE_DEFAULT_CAPACITY = 65536  # 128B × 65536 ≈ 8MB，可容纳 65536 只股票的槽位

SCORE_LAYOUT_APPEND = 0
SCORE_LAYOUT_SLOT = 1

FLAG_VALID = 0x1

_HEADER = struct.Struct("<4sIIIIQ16sQI8x")
_FRAME = struct.Struct("<QII16sffqq16s16s24s16x")
# 帧头前缀（seq/flags/trade_date/ts_code）——槽位探测只看这几项
_FRAME_KEY = struct.Struct("<QII16s")

assert _HEADER.size == SCORE_HEADER_SIZE
assert _FRAME.size == SCORE_FRAME_SIZE
assert _FRAME_KEY.size <= SCORE_FRAME_SIZE


class SegmentFormatError(ValueError):
    """段头/帧内容不符合契约。"""


@dataclass(frozen=True)
class ScoreHeader:
    magic: bytes
    version: int
    header_size: int
    frame_size: int
    capacity: int
    base_seq: int
    release_id: str
    created_ms: int
    layout: int = SCORE_LAYOUT_APPEND

    @property
    def slot_layout(self) -> bool:
        return self.layout == SCORE_LAYOUT_SLOT

    @property
    def size(self) -> int:
        return self.header_size + self.frame_size * self.capacity

    def as_dict(self) -> dict:
        return {
            "magic": self.magic.decode("ascii", "replace"),
            "version": self.version,
            "header_size": self.header_size,
            "frame_size": self.frame_size,
            "capacity": self.capacity,
            "base_seq": self.base_seq,
            "release_id": self.release_id,
            "created_ms": self.created_ms,
            "layout": self.layout,
            "size": self.size,
        }


@dataclass(frozen=True)
class ScoreFrame:
    seq: int
    trade_date: int
    ts_code: str
    score: float
    seal_prob: float
    input_ts: int
    produced_at: int
    release_id: str
    task_id: str
    strategy_id: str
    flags: int = FLAG_VALID

    @property
    def valid(self) -> bool:
        return bool(self.flags & FLAG_VALID)

    @property
    def key(self) -> tuple[int, str]:
        return (self.trade_date, self.ts_code)

    def as_dict(self) -> dict:
        return {
            "seq": self.seq,
            "flags": self.flags,
            "trade_date": self.trade_date,
            "ts_code": self.ts_code,
            "score": self.score,
            "seal_prob": self.seal_prob,
            "input_ts": self.input_ts,
            "produced_at": self.produced_at,
            "release_id": self.release_id,
            "task_id": self.task_id,
            "strategy_id": self.strategy_id,
        }


def uuid_bytes(release_id: str) -> bytes:
    try:
        return uuid.UUID(release_id).bytes
    except (ValueError, AttributeError) as exc:
        raise SegmentFormatError(f"非法 UUID：{release_id!r}") from exc


def uuid_str(raw: bytes) -> str:
    return str(uuid.UUID(bytes=bytes(raw)))


def encode_text(value: str, size: int) -> bytes:
    raw = value.encode("utf-8")
    if len(raw) >= size:
        raise SegmentFormatError(f"字段过长（{len(raw)} >= {size}）：{value!r}")
    return raw + b"\x00" * (size - len(raw))


def decode_text(raw: bytes) -> str:
    return raw.split(b"\x00", 1)[0].decode("utf-8", "replace")


def pack_header(header: ScoreHeader) -> bytes:
    return _HEADER.pack(
        header.magic,
        header.version,
        header.header_size,
        header.frame_size,
        header.capacity,
        header.base_seq,
        uuid_bytes(header.release_id),
        header.created_ms,
        int(header.layout),
    )


def unpack_header(buffer: bytes) -> ScoreHeader:
    if len(buffer) < SCORE_HEADER_SIZE:
        raise SegmentFormatError("段头被截断")
    (
        magic,
        version,
        header_size,
        frame_size,
        capacity,
        base_seq,
        rel,
        created_ms,
        layout,
    ) = _HEADER.unpack_from(buffer, 0)
    if magic != SCORE_MAGIC:
        raise SegmentFormatError(f"magic 不匹配：{magic!r}")
    if version != SCORE_VERSION:
        raise SegmentFormatError(f"不支持的段版本：{version}")
    if header_size != SCORE_HEADER_SIZE or frame_size != SCORE_FRAME_SIZE:
        raise SegmentFormatError(
            f"段头/帧大小不匹配：header={header_size} frame={frame_size}"
        )
    if layout not in (SCORE_LAYOUT_APPEND, SCORE_LAYOUT_SLOT):
        raise SegmentFormatError(f"不支持的段布局：{layout}")
    return ScoreHeader(
        magic=magic,
        version=version,
        header_size=header_size,
        frame_size=frame_size,
        capacity=capacity,
        base_seq=base_seq,
        release_id=str(uuid.UUID(bytes=bytes(rel))),
        created_ms=created_ms,
        layout=layout,
    )


def new_header(
    *,
    capacity: int,
    base_seq: int,
    release_id: str,
    created_ms: Optional[int] = None,
    layout: int = SCORE_LAYOUT_APPEND,
) -> ScoreHeader:
    if capacity <= 0:
        raise SegmentFormatError("capacity 必须为正")
    uuid_bytes(release_id)  # 提前校验，避免写入非法段
    return ScoreHeader(
        magic=SCORE_MAGIC,
        version=SCORE_VERSION,
        header_size=SCORE_HEADER_SIZE,
        frame_size=SCORE_FRAME_SIZE,
        capacity=capacity,
        base_seq=base_seq,
        release_id=release_id,
        created_ms=created_ms if created_ms is not None else int(time.time() * 1000),
        layout=layout,
    )


def pack_frame(frame: ScoreFrame) -> bytes:
    return _FRAME.pack(
        frame.seq,
        frame.flags,
        frame.trade_date,
        encode_text(frame.ts_code, 16),
        frame.score,
        frame.seal_prob,
        frame.input_ts,
        frame.produced_at,
        uuid_bytes(frame.release_id),
        uuid_bytes(frame.task_id),
        encode_text(frame.strategy_id, 24),
    )


def pack_frame_cached(
    frame: ScoreFrame, *, release: bytes, task: bytes, strategy: bytes
) -> bytes:
    """与 `pack_frame` 逐字节相同，但 UUID/策略串由调用方预先编码。

    写者每轮要写几千帧，其中 `release_id`/`task_id`/`strategy_id` 恒定不变；
    每帧都 `uuid.UUID(...)` 解析两次是纯浪费（实测每轮 ~30ms）。
    """
    return _FRAME.pack(
        frame.seq,
        frame.flags,
        frame.trade_date,
        encode_text(frame.ts_code, 16),
        frame.score,
        frame.seal_prob,
        frame.input_ts,
        frame.produced_at,
        release,
        task,
        strategy,
    )


def peek_frame_key(buffer, offset: int = 0) -> tuple[int, int, str]:
    """只解析帧头的 `(seq, trade_date, ts_code)`，不解 UUID/浮点。

    写者探测槽位时只需要这三项；`unpack_frame` 每格都建 `ScoreFrame` 并解析
    两个 UUID，在几千行/轮的写入路径上是热点。
    """
    try:
        seq, _flags, trade_date, ts_code = _FRAME_KEY.unpack_from(buffer, offset)
    except struct.error as exc:  # pragma: no cover - 段被外部截断
        raise SegmentFormatError("帧被截断") from exc
    return seq, trade_date, decode_text(bytes(ts_code))


def unpack_frame(buffer: bytes, offset: int = 0) -> ScoreFrame:
    if len(buffer) - offset < SCORE_FRAME_SIZE:
        raise SegmentFormatError("帧被截断")
    (
        seq,
        flags,
        trade_date,
        ts_code,
        score,
        seal_prob,
        input_ts,
        produced_at,
        rel,
        task,
        strategy,
    ) = _FRAME.unpack_from(buffer, offset)
    return ScoreFrame(
        seq=seq,
        flags=flags,
        trade_date=trade_date,
        ts_code=decode_text(ts_code),
        score=score,
        seal_prob=seal_prob,
        input_ts=input_ts,
        produced_at=produced_at,
        release_id=str(uuid.UUID(bytes=bytes(rel))),
        task_id=str(uuid.UUID(bytes=bytes(task))),
        strategy_id=decode_text(strategy),
    )


def segment_size(capacity: int) -> int:
    if capacity <= 0:
        raise SegmentFormatError("capacity 必须为正")
    return SCORE_HEADER_SIZE + SCORE_FRAME_SIZE * capacity


def frame_offset(index: int) -> int:
    """槽位/追加索引对应的字节偏移（两种布局共用）。"""
    if index < 0:
        raise SegmentFormatError("frame index 不能为负")
    return SCORE_HEADER_SIZE + SCORE_FRAME_SIZE * index


def _fnv1a64(text: str) -> int:
    value = 0xCBF29CE484222325
    for byte in text.encode("utf-8"):
        value ^= byte
        value = (value * 0x100000001B3) & 0xFFFFFFFFFFFFFFFF
    return value


def slot_index(ts_code: str, capacity: int) -> int:
    """`ts_code` 的起始槽位（开放寻址的起点）。读者不需要算它：扫全表即可。"""
    if capacity <= 0:
        raise SegmentFormatError("capacity 必须为正")
    return _fnv1a64(ts_code) % capacity
