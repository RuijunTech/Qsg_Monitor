"""共享内存信号读取器（Python 侧读 quote-ingest 写入的信号序列）。

quote-ingest（Rust）用 shared_memory crate 写信号，机制：
- flink 文件（如 /dev/shm/qsg_aggregation）存 unique_id（如 /shmem_XXX）
- 实际 mmap 在 /dev/shm/shmem_XXX（段数据）

帧格式（与 shared-mem-core/seq.rs 一致，小端）：
    offset 0 : write_seq    u64  （下一个 send_seq）
    offset 8 : write_offset u64  （数据区已写入偏移）
    offset 16: 数据区，每帧 = [send_seq u64 | payload_len u32 | payload JSON bytes]

下游按 send_seq 游标增量读，游标持久化到 SQLite（跨进程重启恢复）。
"""

import json
import logging
import mmap
import os
import sqlite3
import struct
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# 帧头大小：send_seq(8) + payload_len(4)
FRAME_HEADER = 12
DATA_START = 16

# 游标持久化表（独立小表，与 immutable.db 分开，避免语义混淆）
CURSOR_DB = os.getenv("SHM_CURSOR_DB", "/nas/qsg_monitor/state/shm_cursor.db")


class ShmSignalReader:
    """读取共享内存信号序列（按 send_seq 游标增量读）。"""

    def __init__(self, segment_name: str = "/dev/shm/qsg_aggregation") -> None:
        self.segment_name = segment_name
        self._mm: Optional[mmap.mmap] = None
        self._cursor: Optional[int] = None
        self._frame_pos = 0  # 上次扫描到的物理帧位置（避免每次从头扫描）
        self._init_cursor_db()

    # ── 游标持久化 ──────────────────────────────────────────────
    def _init_cursor_db(self) -> None:
        Path(CURSOR_DB).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(CURSOR_DB, timeout=30)
        try:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS shm_cursor ("
                "segment TEXT PRIMARY KEY, next_send_seq INTEGER NOT NULL,"
                "updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
            )
            conn.commit()
        finally:
            conn.close()

    def _load_cursor(self) -> int:
        conn = sqlite3.connect(CURSOR_DB, timeout=30)
        try:
            row = conn.execute(
                "SELECT next_send_seq FROM shm_cursor WHERE segment = ?",
                (self.segment_name,),
            ).fetchone()
            return int(row[0]) if row else 1
        finally:
            conn.close()

    def _save_cursor(self, next_send_seq: int) -> None:
        conn = sqlite3.connect(CURSOR_DB, timeout=30)
        try:
            conn.execute(
                "INSERT OR REPLACE INTO shm_cursor (segment, next_send_seq) VALUES (?, ?)",
                (self.segment_name, next_send_seq),
            )
            conn.commit()
        finally:
            conn.close()

    def reset_cursor(self) -> None:
        """重置游标为 1（quote-ingest 从头重放时调用，避免游标超前读不到新信号）。"""
        self._cursor = 1
        self._frame_pos = 0
        self._save_cursor(1)
        logger.info("shm reader: 重置游标为 1（从头重放）")

    # ── 打开共享内存 ────────────────────────────────────────────
    def open(self) -> bool:
        """打开共享内存段（读 flink → mmap 数据）。失败返回 False。"""
        try:
            # 读 flink 文件得 unique_id
            with open(self.segment_name, "r") as f:
                unique_id = f.read().strip()
            mmap_path = "/dev/shm/" + unique_id.lstrip("/")
            f = open(mmap_path, "rb")
            self._mm = mmap.mmap(f.fileno(), 0, prot=mmap.PROT_READ)
            self._cursor = self._load_cursor()
            self._frame_pos = 0
            logger.info(
                "shm reader: 打开段 %s (unique_id=%s, cursor=%d)",
                self.segment_name, unique_id, self._cursor,
            )
            return True
        except (FileNotFoundError, OSError, ValueError) as exc:
            logger.warning("shm reader: 打开段失败 %s (%s)", self.segment_name, exc)
            self._mm = None
            return False

    def close(self) -> None:
        if self._mm is not None:
            self._mm.close()
            self._mm = None

    # ── 读取信号 ────────────────────────────────────────────────
    def read_signals(self, max_count: Optional[int] = None) -> list[dict]:
        """从游标起读新信号，返回 [SignalData dict]，并推进游标。

        用 `_frame_pos` 高水位避免每次从头扫描；`max_count` 限制单次读取条数
        （replay 极速回放时单次可产几万条，分批读避免 to_thread 阻塞）。
        """
        if self._mm is None:
            return []
        mm = self._mm
        write_offset = struct.unpack_from("<Q", mm, 8)[0]
        cursor = self._cursor or 1
        out = []
        # “最后读到的 send_seq”；初值 cursor-1，使**本轮未读到新帧时游标不前移**
        # （否则空闲期每轮 +1，会把后续真正到达的帧跳过去）。
        last_seq = cursor - 1
        pos = self._frame_pos
        while pos + FRAME_HEADER <= write_offset and (max_count is None or len(out) < max_count):
            send_seq, plen = struct.unpack_from("<QI", mm, DATA_START + pos)
            if send_seq >= cursor:
                payload = mm[
                    DATA_START + pos + FRAME_HEADER: DATA_START + pos + FRAME_HEADER + plen
                ]
                try:
                    out.append(json.loads(payload))
                    last_seq = send_seq
                except json.JSONDecodeError as exc:
                    logger.warning("shm reader: 跳过无法解析的信号帧: %s", exc)
            pos += FRAME_HEADER + plen
        # 推进物理扫描位置（高水位）
        self._frame_pos = pos
        # 游标推进到「最后读到的 send_seq + 1」（send_seq 全局单调递增）
        self._cursor = last_seq + 1
        self._save_cursor(self._cursor)
        return out
