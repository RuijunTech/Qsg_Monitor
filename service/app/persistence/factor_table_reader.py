"""因子快照表读取器（Python 侧 mmap 读 hlib 宿主写的**覆盖式**表）。

布局（与 hlib `qsg-signal-live/src/factor_table.rs` 一致，小端）：

```
表头 16B : magic u32("FSA1"=0x46534131) | version u32 | slot_count u32 | slot_size u32
槽位 N B : [ver u64 | key_len u8 | payload_len u32 | 保留3B | key(≤64B)@16 | payload@80]
```

读取协议（seqlock）：只认 `ver` **偶且非 0** 的槽；读完复查 `ver` 不变，否则跳过。
`read_all()` 扫全表 → `{(signal, symbol): SignalData dict}`（同 key 只应有一槽）。

为什么不是游标：宿主按 `(signal,symbol)` **原地覆盖**，表即"最新状态"，没有增量序列。

扫描加速：``ver`` 是等步长（`slot_size`）分布的 u64，用 numpy 的 strided view 一次
`!=` 比较即可挑出变化的槽（65k 槽 ~0.5ms，纯 Python 逐槽 ``struct.unpack`` 要 ~11ms）。
seqlock 语义不变：依旧「先快照 ver → 拷贝 key/payload → 再向量化复查 ver」，只有前后
``ver`` 完全没变（写入落在快照前或拷贝后）的槽才提交。numpy 缺失时自动回退纯 Python 扫描。
"""

from __future__ import annotations

import json
import logging
import mmap
import struct
import threading
from typing import Any, Optional

logger = logging.getLogger(__name__)

try:  # numpy 随 pandas 一起进环境；单测/精简环境缺它时退回纯 Python 扫描
    import numpy as _np
except ImportError:  # pragma: no cover - 取决于部署环境
    _np = None

MAGIC = 0x46534131
HEADER_SIZE = 16
KEY_OFF = 16
KEY_CAP = 64
PAYLOAD_OFF = 80


class FactorTableReader:
    """读因子快照表（按段名/flink 路径）。"""

    def __init__(self, segment_name: str) -> None:
        self.segment_name = segment_name
        self._mm: Optional[mmap.mmap] = None
        self._slot_count = 0
        self._slot_size = 0
        # 增量读取缓存：slot_index -> 上次**成功解码**的偶数 ver。
        # 段重建（宿主重启）会让 ver 归零，因此 open()/close() 必须清空，
        # 否则新表里 ver 恰好相同的槽会被误判为「未变」而漏读。
        # numpy 可用时用同一语义的 u64 数组（512KB / 65k 槽），扫描走 C 循环。
        self._seen_ver: dict[int, int] = {}
        self._seen_vers_np: Any = None
        self._lock = threading.Lock()

    def open(self) -> bool:
        """打开并校验表头；失败返回 False（不抛异常）。"""
        try:
            with open(self.segment_name) as f:
                uid = f.read().strip()
            path = "/dev/shm/" + uid.lstrip("/")
            fh = open(path, "rb")
            self._mm = mmap.mmap(fh.fileno(), 0, prot=mmap.PROT_READ)
            magic, _ver, slot_count, slot_size = struct.unpack_from("<IIII", self._mm, 0)
            if magic != MAGIC or slot_count == 0 or slot_size <= PAYLOAD_OFF:
                logger.warning("factor table: 表头非法（magic=%#x slots=%d size=%d）", magic, slot_count, slot_size)
                self._mm.close()
                self._mm = None
                return False
            self._slot_count, self._slot_size = slot_count, slot_size
            # 新段/重开：ver 可能归零，缓存必须失效
            self._seen_ver.clear()
            self._seen_vers_np = (
                _np.zeros(slot_count, dtype=_np.uint64) if _np is not None else None
            )
            return True
        except (FileNotFoundError, OSError, ValueError, struct.error) as exc:
            logger.debug("factor table: 打开失败 %s (%s)", self.segment_name, exc)
            self._mm = None
            return False

    def close(self) -> None:
        if self._mm is not None:
            self._mm.close()
            self._mm = None
        self._seen_ver.clear()
        self._seen_vers_np = None

    def read_all(self) -> dict[tuple[str, str], dict[str, Any]]:
        """扫全表，返回 `{(signal, symbol): SignalData dict}`。"""
        mm = self._mm
        if mm is None:
            return {}
        out: dict[tuple[str, str], dict[str, Any]] = {}
        for i in range(self._slot_count):
            b = HEADER_SIZE + i * self._slot_size
            v1 = struct.unpack_from("<Q", mm, b)[0]
            if v1 == 0 or v1 % 2 == 1:
                continue  # 空槽 / 写入中
            key_len = mm[b + 8]
            payload_len = struct.unpack_from("<I", mm, b + 9)[0]
            if key_len == 0 or payload_len == 0:
                continue
            key = mm[b + KEY_OFF : b + KEY_OFF + key_len]
            payload = mm[b + PAYLOAD_OFF : b + PAYLOAD_OFF + payload_len]
            # seqlock 复查：读期间 ver 变了 → 丢弃本槽
            if struct.unpack_from("<Q", mm, b)[0] != v1:
                continue
            try:
                frame = json.loads(payload)
            except json.JSONDecodeError:
                continue
            text = key.decode("utf-8", "replace")
            if "\0" not in text:
                continue
            name, symbol = text.split("\0", 1)
            out[(name, symbol)] = frame
        return out

    def read_changed(self) -> dict[tuple[str, str], dict[str, Any]]:
        """增量版 ``read_all``：只返回自上次调用以来 ``ver`` 变化的槽。

        语义等价性：宿主按 ``(signal, symbol)`` **原地覆盖**，槽的 ``ver`` 只在该槽被写
        时 +2 递增，因此「ver 变化的槽」==「自上次调用后被写过的信号」。这与
        ``factor_store.update_factors`` 的「后到覆盖、幂等」语义一一对应；首次调用
        （缓存为空，含 open() 之后）等价于全量 ``read_all``。

        注意：
        - **不能**用单次返回结果代替 factor_store 的最新值全表（截面排名需要全量）。
        - 只缓存「读完复查 ver 未变且 JSON 解码成功」的槽；写入中（奇 ver）/坏帧
          不缓存 → 下一拍重试，与全量实现的重试行为一致。
        - 本实例带可变状态，调用方需单消费者；跨线程调用由 ``_lock`` 串行化。
        """
        mm = self._mm
        if mm is None:
            return {}
        with self._lock:
            if self._seen_vers_np is not None:
                return self._read_changed_np(mm)
            return self._read_changed_py(mm)

    def _read_changed_np(self, mm: mmap.mmap) -> dict[tuple[str, str], dict[str, Any]]:
        """``read_changed`` 的 numpy 实现：一次 strided 比较挑出候选槽。

        seqlock 语义与 ``_read_changed_py`` 完全一致：
        1. ``v0`` = 整表 ver 快照（C 循环，~0.5ms/65k 槽）；
        2. 只对「偶数非 0 且 != seen」的候选槽**拷贝** key/payload；
        3. 拷贝全部完成后一次性向量化复查 ``ver == v0``，变了就丢弃（下拍重试）；
        4. 解码成功才提交 ``seen``。
        """
        slot_size = self._slot_size
        vers = _np.ndarray(
            (self._slot_count,), dtype=_np.uint64, buffer=mm,
            offset=HEADER_SIZE, strides=(slot_size,),
        )
        v0 = vers.copy()
        seen = self._seen_vers_np
        cand = _np.nonzero((v0 != seen) & (v0 != 0) & ((v0 & 1) == 0))[0]
        if cand.size == 0:
            return {}

        # 先拷贝（mm[slice] 返回 bytes，天然是时间点快照），再复查 ver。
        raw: list[tuple[int, int, bytes, bytes]] = []  # (pos, slot, key, payload)
        for pos, i in enumerate(cand.tolist()):
            b = HEADER_SIZE + i * slot_size
            key_len = mm[b + 8]
            payload_len = struct.unpack_from("<I", mm, b + 9)[0]
            if key_len == 0 or payload_len == 0:
                continue
            key = mm[b + KEY_OFF : b + KEY_OFF + key_len]
            payload = mm[b + PAYLOAD_OFF : b + PAYLOAD_OFF + payload_len]
            raw.append((pos, i, key, payload))
        if not raw:
            return {}

        stable = (vers[cand] == v0[cand]).tolist()  # 拷贝期间被写 → False
        out: dict[tuple[str, str], dict[str, Any]] = {}
        committed: list[int] = []
        for pos, i, key, payload in raw:
            if not stable[pos]:
                continue  # 读期间被写：下拍重试
            text = key.decode("utf-8", "replace")
            if "\0" not in text:
                continue
            try:
                frame = json.loads(payload)
            except json.JSONDecodeError:
                continue  # 坏帧不缓存，下拍重试
            name, symbol = text.split("\0", 1)
            out[(name, symbol)] = frame
            committed.append(i)
        if committed:
            idx = _np.asarray(committed, dtype=_np.int64)
            seen[idx] = v0[idx]  # 仅成功解码后记录
        return out

    def _read_changed_py(self, mm: mmap.mmap) -> dict[tuple[str, str], dict[str, Any]]:
        """``read_changed`` 的纯 Python 实现（numpy 缺失时的回退）。"""
        out: dict[tuple[str, str], dict[str, Any]] = {}
        seen = self._seen_ver
        for i in range(self._slot_count):
            b = HEADER_SIZE + i * self._slot_size
            v1 = struct.unpack_from("<Q", mm, b)[0]
            if v1 == 0 or v1 % 2 == 1:
                continue  # 空槽 / 写入中
            if seen.get(i) == v1:
                continue  # 该槽自上次以来未变，跳过解码
            key_len = mm[b + 8]
            payload_len = struct.unpack_from("<I", mm, b + 9)[0]
            if key_len == 0 or payload_len == 0:
                continue
            key = mm[b + KEY_OFF : b + KEY_OFF + key_len]
            payload = mm[b + PAYLOAD_OFF : b + PAYLOAD_OFF + payload_len]
            # seqlock 复查：读期间 ver 变了 → 丢弃本槽（下拍重来）
            if struct.unpack_from("<Q", mm, b)[0] != v1:
                continue
            try:
                frame = json.loads(payload)
            except json.JSONDecodeError:
                continue  # 坏帧不缓存，下拍重试
            text = key.decode("utf-8", "replace")
            if "\0" not in text:
                continue
            name, symbol = text.split("\0", 1)
            out[(name, symbol)] = frame
            seen[i] = v1  # 仅成功解码后记录
        return out

    def signature(self) -> int:
        """所有槽 ``ver`` 之和（只读 u64，不解码 payload）。

        ``ver`` 每写一次只增（+2），因此**和不变 ⇔ 没有任何槽被写过**。
        供调用方在无新数据时跳过整轮全量 ``read_all``。段未打开返回 -1。
        """
        mm = self._mm
        if mm is None:
            return -1
        slot_size = self._slot_size
        with self._lock:
            if _np is not None:
                vers = _np.ndarray(
                    (self._slot_count,), dtype=_np.uint64, buffer=mm,
                    offset=HEADER_SIZE, strides=(slot_size,),
                )
                return int(vers.sum(dtype=_np.uint64))
            total = 0
            for i in range(self._slot_count):
                total += struct.unpack_from("<Q", mm, HEADER_SIZE + i * slot_size)[0]
        return total

    def read_signals(self) -> list[dict[str, Any]]:
        """返回全部最新 SignalData（list，供 `factor_store.update_factors`）。"""
        return list(self.read_all().values())
