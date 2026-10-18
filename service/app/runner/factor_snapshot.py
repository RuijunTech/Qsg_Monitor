"""因子段读取（P3-06）：全表 ver 向量签名 + seqlock 逐槽复读。

段布局与 hlib `factor_table.rs` 一致（小端）：

```text
header 16B : magic "FSA1" | version=1 | slot_count | slot_size
slot       : ver u64 | key_len u8 | payload_len u32 | pad 3B | key 64B | payload
```

读取策略（决策 D3）：

1. 读前扫一遍全表 `ver` 得签名 V1；
2. 逐槽读 key/payload，只接受「ver 偶且非 0，读完复查 ver 不变」的槽；
3. 读后再扫一遍得 V2；V1 != V2 时重试一次（写端持续覆盖时可能仍不稳定，
   此时照常返回数据并标记 ``stable=False``，由 Runner 决定是否参与本轮推理）。

签名用全表 ver 向量的 BLAKE2b 摘要表示，比较成本与槽数线性、内存常数。
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator, Optional

try:  # numpy 已在服务环境里（模型运行时依赖 pandas），但保持纯标准库可运行
    import numpy as _np
except ImportError:  # pragma: no cover - 退化为逐槽 struct 扫描
    _np = None

FACTOR_MAGIC = 0x46534131
FACTOR_VERSION = 1
HEADER_SIZE = 16
KEY_OFF = 16
KEY_CAP = 64
PAYLOAD_OFF = 80

SHM_DIR_ENV = "QSG_SHM_DIR"
DEFAULT_SHM_DIR = "/dev/shm"


class FactorSnapshotError(RuntimeError):
    """段不存在/表头非法/文件截断。"""


@dataclass(frozen=True)
class FactorValue:
    signal: str
    symbol: str
    payload: dict
    ver: int
    slot: int

    @property
    def key(self) -> tuple[str, str]:
        return (self.signal, self.symbol)


@dataclass(frozen=True)
class FactorReading:
    values: dict[tuple[str, str], FactorValue]
    signature: bytes
    stable: bool
    slot_count: int
    slot_size: int
    # 自上次 `read()` 以来 key 发生变化（更新/删除）的 `(signal, symbol)` 列表；
    # `None` 表示调用方不能据此做增量更新（必须全量重建）。
    changed: Optional[tuple[tuple[str, str], ...]] = None

    def by_signal(self) -> dict[str, dict[str, FactorValue]]:
        grouped: dict[str, dict[str, FactorValue]] = {}
        for value in self.values.values():
            grouped.setdefault(value.signal, {})[value.symbol] = value
        return grouped

    def __len__(self) -> int:
        return len(self.values)


def shm_dir() -> Path:
    return Path(os.getenv(SHM_DIR_ENV, "").strip() or DEFAULT_SHM_DIR)


def resolve_segment_path(source: str | Path) -> Path:
    """接受三种写法：段文件绝对路径 / flink 文件 / 段名。"""
    path = Path(source)
    if path.is_file():
        try:
            with path.open("rb") as fh:
                head = fh.read(4)
        except OSError as exc:
            raise FactorSnapshotError(f"无法读取段/flink：{path}") from exc
        if head == struct.pack("<I", FACTOR_MAGIC):  # 直接给了段文件
            return path
        try:
            text = path.read_text(encoding="utf-8").strip()
        except (UnicodeDecodeError, ValueError) as exc:
            raise FactorSnapshotError(f"非法 flink/段：{path}") from exc
        if text:  # flink：内容是段 id（可能带前导 /）
            return shm_dir() / text.lstrip("/")
        return path
    if path.is_absolute():
        return path
    return shm_dir() / str(source).lstrip("/")


def _ver_at(mm, offset: int) -> int:
    return int.from_bytes(mm[offset : offset + 8], "little")


class FactorSnapshot:
    def __init__(self, path: str | Path) -> None:
        self.path = resolve_segment_path(path)
        try:
            self._fh = self.path.open("rb")
        except FileNotFoundError as exc:
            raise FactorSnapshotError(f"因子段不存在：{self.path}") from exc
        self._size = os.fstat(self._fh.fileno()).st_size
        self._mm = None
        self._open()

    def _open(self) -> None:
        if self._size < HEADER_SIZE:
            self._fh.close()
            raise FactorSnapshotError(f"因子段过小：{self.path}")
        header = self._fh.read(HEADER_SIZE)
        magic, version, slot_count, slot_size = struct.unpack("<IIII", header)
        if magic != FACTOR_MAGIC:
            self._fh.close()
            raise FactorSnapshotError(f"magic 非法：0x{magic:08x}")
        if version != FACTOR_VERSION:
            self._fh.close()
            raise FactorSnapshotError(f"表版本不支持：{version}")
        if slot_count == 0 or slot_size <= PAYLOAD_OFF + 8:
            self._fh.close()
            raise FactorSnapshotError(f"槽参数非法：{slot_count}x{slot_size}")
        expected = HEADER_SIZE + slot_count * slot_size
        if self._size < expected:
            self._fh.close()
            raise FactorSnapshotError(f"段被截断：{self._size} < {expected}")
        self.slot_count = slot_count
        self.slot_size = slot_size
        import mmap

        self._mm = mmap.mmap(self._fh.fileno(), expected, access=mmap.ACCESS_READ)
        # 增量读缓存：slot_index → 已解码的 FactorValue（含其 ver）。
        # 因子宿主按槽原地覆盖、ver 每写一次 +2，因此“ver 未变的槽”无需重新解码。
        self._cache: dict[int, FactorValue] = {}
        # key → 最新值（增量维护，避免每轮从 41k 条缓存重建字典）。
        self._by_key: dict[tuple[str, str], FactorValue] = {}
        # 本次 `read()` 内累积的变更 key（更新/删除），供调用方增量重建。
        self._changed: list[tuple[str, str]] = []
        # 上一次 `read()` 返回过不稳定快照：那次消费掉的变更调用方没看到，
        # 下一次稳定快照必须让调用方全量重建（不能只给增量）。
        self._unstable_seen = False
        # 全表 ver 的零拷贝 strided 视图（stride = slot_size）：整表比对从
        # 65536 次 Python 循环降为一次 numpy 向量比较。
        self._ver_view = None
        self._seen = None
        if _np is not None:
            try:
                self._ver_view = _np.ndarray(
                    shape=(self.slot_count,),
                    dtype="<u8",
                    buffer=self._mm,
                    offset=HEADER_SIZE,
                    strides=(self.slot_size,),
                )
                self._seen = _np.zeros(self.slot_count, dtype="<u8")
            except (TypeError, ValueError):  # pragma: no cover - 段不满足视图需求
                self._ver_view = None
                self._seen = None

    # ---- 基础读取 ----

    def _slot_offset(self, index: int) -> int:
        return HEADER_SIZE + index * self.slot_size

    def versions(self) -> tuple[int, ...]:
        assert self._mm is not None
        if self._ver_view is not None:
            return tuple(self._ver_view.tolist())
        step = self.slot_size
        return tuple(
            int.from_bytes(self._mm[off : off + 8], "little")
            for off in range(HEADER_SIZE, HEADER_SIZE + self.slot_count * step, step)
        )

    def signature(self) -> bytes:
        if self._ver_view is not None:
            # 与 versions() + blake2b 逐字节等价：strided 视图 tobytes 即为每槽 LE u64 串联
            return hashlib.blake2b(self._ver_view.tobytes(), digest_size=16).digest()
        versions = self.versions()
        digest = hashlib.blake2b(digest_size=16)
        digest.update(b"".join(v.to_bytes(8, "little") for v in versions))
        return digest.digest()

    def _ver_snapshot(self):
        """全表 ver 的时间点快照（numpy：~0.3ms；退化路径：逐槽读）。"""
        if self._ver_view is not None:
            return self._ver_view.copy()
        assert self._mm is not None
        return [
            _ver_at(self._mm, self._slot_offset(i)) for i in range(self.slot_count)
        ]

    @staticmethod
    def _same_vers(left, right) -> bool:
        if _np is not None and isinstance(left, _np.ndarray):
            return bool((left == right).all())
        return left == right

    def _read_slot(self, index: int) -> Optional[FactorValue]:
        assert self._mm is not None
        base = self._slot_offset(index)
        ver = _ver_at(self._mm, base)
        if ver == 0 or ver % 2 == 1:
            return None
        key_len = self._mm[base + 8]
        payload_len = int.from_bytes(self._mm[base + 9 : base + 13], "little")
        if key_len == 0 or key_len > KEY_CAP or payload_len > self.slot_size - PAYLOAD_OFF:
            return None
        key_raw = bytes(self._mm[base + KEY_OFF : base + KEY_OFF + key_len])
        payload_raw = bytes(
            self._mm[base + PAYLOAD_OFF : base + PAYLOAD_OFF + payload_len]
        )
        if _ver_at(self._mm, base) != ver:  # 读中变化：丢弃本槽
            return None
        try:
            signal, _, symbol = key_raw.decode("utf-8").partition("\0")
            payload = json.loads(payload_raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not signal or not symbol or not isinstance(payload, dict):
            return None
        return FactorValue(signal=signal, symbol=symbol, payload=payload, ver=ver, slot=index)

    def iter_values(self) -> Iterator[FactorValue]:
        """全表扫描并逐槽解码（不做缓存；监控/一次性读取用）。"""
        for index in range(self.slot_count):
            value = self._read_slot(index)
            if value is not None:
                yield value

    def _refresh_cache(self) -> None:
        """把自上次扫描以来 ver 变化的槽解码进缓存（增量，降 CPU）。

        41k 非空槽的全量 `json.loads` 在本项目实测约 700ms/次，而 Runner 每 2s 就要
        一轮推理；宿主只是原地覆盖并递增 ver，未变槽的值与上次完全一致，不必重解。
        空槽（ver=0）从缓存里移除；写入中（奇 ver）的槽留到下轮再试。
        """
        mm = self._mm
        assert mm is not None
        view = self._ver_view
        seen = self._seen
        if view is not None:
            indices = _np.nonzero(view != seen)[0].tolist()
        else:
            indices = range(self.slot_count)
        for index in indices:
            ver = int(view[index]) if view is not None else _ver_at(
                mm, self._slot_offset(index)
            )
            if ver == 0:
                old = self._drop(index)
                if old is not None:
                    self._changed.append(old.key)
                if seen is not None:
                    seen[index] = 0
                continue
            if ver % 2 == 1:
                continue  # 写入中：不记 ver，下轮再试
            cached = self._cache.get(index)
            if cached is not None and cached.ver == ver:
                if seen is not None:
                    seen[index] = ver
                continue
            value = self._read_slot(index)
            if value is None:
                continue  # 读中变化/坏帧：不记 ver，下轮再试
            if cached is not None and cached.key != value.key:
                # 槽被宿主复用给另一个 (signal, symbol)：旧 key 必须消失，
                # 否则 `values` 会残留一条幽灵值。
                if self._by_key.get(cached.key) is cached:
                    self._by_key.pop(cached.key, None)
                self._changed.append(cached.key)
            self._cache[index] = value
            self._by_key[value.key] = value
            self._changed.append(value.key)
            if seen is not None:
                seen[index] = ver

    def _drop(self, index: int) -> Optional[FactorValue]:
        old = self._cache.pop(index, None)
        if old is not None and self._by_key.get(old.key) is old:
            self._by_key.pop(old.key, None)
        return old

    def _values(self) -> dict[tuple[str, str], FactorValue]:
        return dict(self._by_key)

    # ---- 稳定快照 ----

    def read(self, *, retries: int = 1) -> FactorReading:
        """取一轮稳定快照：签名前后一致才返回 `stable=True`。

        读的是增量缓存（只解码 ver 变化的槽），但 `values` 仍是**全表最新值**，
        与“每次全量扫表”语义等价（宿主原地覆盖，未变槽的值不变）。
        """
        # 变更累积要跨重试保留：第 1 次 `_refresh_cache` 已把变更写进缓存，
        # 第 2 次只会看到新变更，重置会丢掉第 1 次的
        self._changed = []
        for _ in range(retries + 1):
            before = self._ver_snapshot()
            self._refresh_cache()
            after = self._ver_snapshot()
            if self._same_vers(before, after):
                changed = None if self._unstable_seen else tuple(self._changed)
                self._unstable_seen = False
                return FactorReading(
                    values=self._values(),
                    signature=self.signature(),
                    stable=True,
                    slot_count=self.slot_count,
                    slot_size=self.slot_size,
                    changed=changed,
                )
        self._unstable_seen = True
        return FactorReading(
            values=self._values(),
            signature=self.signature(),
            stable=False,
            slot_count=self.slot_count,
            slot_size=self.slot_size,
            # 不稳定快照会被调用方整轮丢弃：这里的变更不可依赖，让它全量重建。
            changed=None,
        )

    def close(self) -> None:
        if self._mm is not None:
            self._mm.close()
            self._mm = None
        self._cache.clear()
        self._by_key.clear()
        self._ver_view = None
        self._seen = None
        if not self._fh.closed:
            self._fh.close()

    def __enter__(self) -> "FactorSnapshot":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
