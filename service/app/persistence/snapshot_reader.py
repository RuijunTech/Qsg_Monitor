"""MarketSnapshotStore 快照读取器（Python 侧 mmap 读全市场快照）。

Rust quote-ingest 的 MarketSnapshotStore 用共享内存维护全市场快照：
- 元数据：市场时间 / tick 计数 / 最近 tick 时间（连接监控）
- 快照槽：每只股票的最新状态（价格/涨跌幅/涨停价/昨收/盘口/封板状态）

布局（小端）：
  offset 0 : Meta（64B）
    market_time_ns: i64  最新市场时间（当日纳秒）
    tick_count:     u64  累计 tick 数
    last_tick_ns:   i64  最近 tick 的 data_time
    stock_count:    u64  已注册股票数
  offset 64: 快照槽（每槽 256B）
    槽 = [symbol 16B | price f64 | pct_chg f64 | upper_limit f64 | pre_close f64
         | bid_p1 f64 | bid_v1 i64 | ask_p1 f64 | ask_v1 i64
         | is_sealed u8 | seal_state 32B | seal_amount f64 | is_one_word u8]
"""

import logging
import mmap
import os
import struct
from typing import Optional

logger = logging.getLogger(__name__)

SLOT_SIZE = 256
META_SIZE = 64
SLOTS_OFFSET = META_SIZE

# 槽字段偏移（与 Rust snapshot_store.rs 一致）
OFF_SYMBOL = 0
OFF_PRICE = 16
OFF_PCT_CHG = 24
OFF_UPPER_LIMIT = 32
OFF_PRE_CLOSE = 40
OFF_BID_P1 = 48
OFF_BID_V1 = 56
OFF_ASK_P1 = 64
OFF_ASK_V1 = 72
OFF_IS_SEALED = 80
OFF_SEAL_STATE = 81  # 32 字节
OFF_SEAL_AMOUNT = 113
OFF_IS_ONE_WORD = 121
OFF_FIRST_SEAL_TIME_NS = 122  # i64 首封时间（当日纳秒）
# issue #55 新增：原始 tick 数据（竞价/非竞价判断与计算在 Python 端）
OFF_TICK_TIME_NS = 130  # i64 最新 tick 时间戳（data_time）
OFF_BID_P2 = 138  # f64 买二价
OFF_BID_V2 = 146  # i64 买二量
OFF_ASK_P2 = 154  # f64 卖二价
OFF_ASK_V2 = 162  # i64 卖二量
# 累计成交额/成交量（看板「金额」列的唯一来源；原始 tick 字段搬运，不做计算）
OFF_AMOUNT = 170  # f64 累计成交额（元）
OFF_ACC_VOLUME = 178  # i64 累计成交量（股）


def _ns_to_hms(ns: int) -> str:
    """当日纳秒（0 点起算）→ 'HH:MM:SS'。"""
    if ns <= 0:
        return ""
    secs = ns // 1_000_000_000
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


class MarketSnapshotReader:
    """读取全市场快照（共享内存 mmap）。"""

    def __init__(self, segment_name: str = "/dev/shm/qsg_aggregation_snapshot") -> None:
        self.segment_name = segment_name
        self._mm: Optional[mmap.mmap] = None

    def open(self) -> bool:
        """打开快照共享内存（读 flink → mmap）。失败返回 False。"""
        try:
            with open(self.segment_name, "r") as f:
                unique_id = f.read().strip()
            mmap_path = "/dev/shm/" + unique_id.lstrip("/")
            f = open(mmap_path, "rb")
            self._mm = mmap.mmap(f.fileno(), 0, prot=mmap.PROT_READ)
            return True
        except (FileNotFoundError, OSError, ValueError) as exc:
            logger.warning("snapshot reader: 打开失败 %s (%s)", self.segment_name, exc)
            self._mm = None
            return False

    def close(self) -> None:
        if self._mm is not None:
            self._mm.close()
            self._mm = None

    # ── 元数据 ────────────────────────────────────────────────
    def market_time(self) -> str:
        """最新市场时间（HH:MM:SS）。"""
        if self._mm is None:
            return ""
        ns = struct.unpack_from("<q", self._mm, 0)[0]
        return _ns_to_hms(ns)

    def tick_count(self) -> int:
        """累计 tick 数（播放速度检验）。"""
        if self._mm is None:
            return 0
        return struct.unpack_from("<Q", self._mm, 8)[0]

    def last_tick_ns(self) -> int:
        """最近 tick 的 data_time（连接监控）。"""
        if self._mm is None:
            return 0
        return struct.unpack_from("<q", self._mm, 16)[0]

    def stock_count(self) -> int:
        if self._mm is None:
            return 0
        return struct.unpack_from("<Q", self._mm, 24)[0]

    # ── 快照 ────────────────────────────────────────────────
    def read_snapshots(self) -> dict[str, dict]:
        """读取全市场快照，返回 {symbol: {price, pct_chg, ...}}。"""
        if self._mm is None:
            return {}
        stock_count = self.stock_count()
        out = {}
        for i in range(stock_count):
            base = SLOTS_OFFSET + i * SLOT_SIZE
            sym_bytes = self._mm[base + OFF_SYMBOL: base + OFF_SYMBOL + 16]
            symbol = sym_bytes.rstrip(b"\x00").decode("utf-8", "replace")
            if not symbol:
                continue
            out[symbol] = {
                "price": struct.unpack_from("<d", self._mm, base + OFF_PRICE)[0],
                "pct_chg": struct.unpack_from("<d", self._mm, base + OFF_PCT_CHG)[0],
                "upper_limit": struct.unpack_from("<d", self._mm, base + OFF_UPPER_LIMIT)[0],
                "pre_close": struct.unpack_from("<d", self._mm, base + OFF_PRE_CLOSE)[0],
                "bid_p1": struct.unpack_from("<d", self._mm, base + OFF_BID_P1)[0],
                "bid_v1": struct.unpack_from("<q", self._mm, base + OFF_BID_V1)[0],
                "ask_p1": struct.unpack_from("<d", self._mm, base + OFF_ASK_P1)[0],
                "ask_v1": struct.unpack_from("<q", self._mm, base + OFF_ASK_V1)[0],
                "is_sealed": self._mm[base + OFF_IS_SEALED] != 0,
                "seal_state": self._mm[base + OFF_SEAL_STATE: base + OFF_SEAL_STATE + 32]
                .rstrip(b"\x00").decode("utf-8", "replace"),
                "seal_amount": struct.unpack_from("<d", self._mm, base + OFF_SEAL_AMOUNT)[0],
                "is_one_word": self._mm[base + OFF_IS_ONE_WORD] != 0,
                "first_seal_time": _ns_to_hms(struct.unpack_from("<q", self._mm, base + OFF_FIRST_SEAL_TIME_NS)[0]),
                # issue #55：原始 tick 时间戳 + 二档盘口（竞价/非竞价计算用）
                "tick_time_ns": struct.unpack_from("<q", self._mm, base + OFF_TICK_TIME_NS)[0],
                "bid_p2": struct.unpack_from("<d", self._mm, base + OFF_BID_P2)[0],
                "bid_v2": struct.unpack_from("<q", self._mm, base + OFF_BID_V2)[0],
                "ask_p2": struct.unpack_from("<d", self._mm, base + OFF_ASK_P2)[0],
                "ask_v2": struct.unpack_from("<q", self._mm, base + OFF_ASK_V2)[0],
                # 累计成交额/量（元/股）
                "amount": struct.unpack_from("<d", self._mm, base + OFF_AMOUNT)[0],
                "acc_volume": struct.unpack_from("<q", self._mm, base + OFF_ACC_VOLUME)[0],
            }
        return out
