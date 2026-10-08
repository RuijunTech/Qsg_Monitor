"""因子快照表读取器（Python 侧 mmap 读 hlib 宿主写的**覆盖式**表）。

布局（与 hlib `qsg-signal-live/src/factor_table.rs` 一致，小端）：

```
表头 16B : magic u32("FSA1"=0x46534131) | version u32 | slot_count u32 | slot_size u32
槽位 N B : [ver u64 | key_len u8 | payload_len u32 | 保留3B | key(≤64B)@16 | payload@80]
```

读取协议（seqlock）：只认 `ver` **偶且非 0** 的槽；读完复查 `ver` 不变，否则跳过。
`read_all()` 扫全表 → `{(signal, symbol): SignalData dict}`（同 key 只应有一槽）。

为什么不是游标：宿主按 `(signal,symbol)` **原地覆盖**，表即"最新状态"，没有增量序列。
"""

from __future__ import annotations

import json
import logging
import mmap
import struct
import threading
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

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
        self._seen_ver: dict[int, int] = {}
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
            self._seen_ver.clear()  # 新段/重开：ver 可能归零，缓存失效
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
        - **不能**用它替代 score worker 的 ``read_all``（截面排名需要全量）。
        - 只缓存「读完复查 ver 未变且 JSON 解码成功」的槽；写入中（奇 ver）/坏帧
          不缓存 → 下一拍重试，与全量实现的重试行为一致。
        - 本实例带可变状态，调用方需单消费者；跨线程调用由 ``_lock`` 串行化。
        """
        mm = self._mm
        if mm is None:
            return {}
        out: dict[tuple[str, str], dict[str, Any]] = {}
        with self._lock:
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
        total = 0
        slot_size = self._slot_size
        with self._lock:
            for i in range(self._slot_count):
                total += struct.unpack_from("<Q", mm, HEADER_SIZE + i * slot_size)[0]
        return total

    def read_signals(self) -> list[dict[str, Any]]:
        """返回全部最新 SignalData（list，供 `factor_store.update_factors`）。"""
        return list(self.read_all().values())
