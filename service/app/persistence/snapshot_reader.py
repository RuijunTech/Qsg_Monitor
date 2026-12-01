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
         | is_sealed u8 | seal_state 32B | seal_amount f64 | is_one_word u8
         | ... | amount f64 | acc_volume i64 | open f64 | high f64 | low f64]

槽布局版本（Meta offset 32）：
  0/1 = 旧布局（无 open/high/low），2 = 含当日开/高/低。
  读端按此值判断新增字段是否可用；旧写端读到的会是 0，按缺失（None）处理，
  不会把"没写过的 0 字节"当成真实价格 0。
"""

import logging
import mmap
import os
import struct
from functools import lru_cache
from typing import Optional

logger = logging.getLogger(__name__)

try:  # numpy 是可选加速（缺了就回退逐槽 struct 路径）
    import numpy as _np
except ImportError:  # pragma: no cover - 环境无 numpy
    _np = None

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
# 当日开/高/低（布局版本 2 起；日频因子 f1/f4 盘中需要「当日」值）
OFF_OPEN = 186  # f64
OFF_HIGH = 194  # f64
OFF_LOW = 202  # f64
# 布局版本 3 起：封板判定内置（替代 libseal_signal.so）后新增
OFF_FIRST_TOUCH_TIME_NS = 210  # i64 首触时间（当日纳秒）
OFF_ZHABAN_COUNT = 218  # u32 炸板次数

#: Meta 内的布局版本偏移（旧写端该区域为 0）。
OFF_LAYOUT_VERSION = 32
#: 带 open/high/low 的最低布局版本。
LAYOUT_VERSION_WITH_OHLC = 2
#: 带 first_touch_time / zhaban_count 的最低布局版本（封板判定内置）。
LAYOUT_VERSION_WITH_SEAL_STATE = 3


def _hms_from_secs(secs: int) -> str:
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


@lru_cache(maxsize=4096)
def _hms_cached(secs: int) -> str:
    """按「秒」缓存格式化结果：同一拍 5000+ 只票的首封时间大量重复。"""
    return _hms_from_secs(secs)


def _ns_to_hms(ns: int) -> str:
    """当日纳秒（0 点起算）→ 'HH:MM:SS'。"""
    if ns <= 0:
        return ""
    return _hms_cached(ns // 1_000_000_000)


# 槽位 → 代码 的映射在一个段生命周期内不变（段重建会换 unique_id）。
_SYM_CACHE: dict[tuple[str, str, int], list[str]] = {}
_SYM_CACHE_MAX = 8

# 列式读取供的列（看板 5 张快照表只需这几列）：列名 → (槽内偏移, dtype)
# 与 dict 路径的键同名，便于两者结果逐字段对照。
COLUMN_LAYOUT: dict[str, tuple[int, str]] = {
    "tick_time_ns": (OFF_TICK_TIME_NS, "<i8"),
    "price": (OFF_PRICE, "<f8"),
    "pre_close": (OFF_PRE_CLOSE, "<f8"),
    "amount": (OFF_AMOUNT, "<f8"),
    "bid_p1": (OFF_BID_P1, "<f8"),
    "bid_v1": (OFF_BID_V1, "<i8"),
    "upper_limit": (OFF_UPPER_LIMIT, "<f8"),
}


def numpy_available() -> bool:
    return _np is not None


class MarketSnapshotReader:
    """读取全市场快照（共享内存 mmap）。"""

    def __init__(self, segment_name: str = "/dev/shm/qsg_aggregation_snapshot") -> None:
        self.segment_name = segment_name
        self._mm: Optional[mmap.mmap] = None
        self._unique_id = ""

    def open(self) -> bool:
        """打开快照共享内存（读 flink → mmap）。失败返回 False。"""
        try:
            with open(self.segment_name, "r") as f:
                unique_id = f.read().strip()
            mmap_path = "/dev/shm/" + unique_id.lstrip("/")
            f = open(mmap_path, "rb")
            self._mm = mmap.mmap(f.fileno(), 0, prot=mmap.PROT_READ)
            self._unique_id = unique_id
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
    def market_time_ns(self) -> int:
        """最新市场时间（当日内纳秒；0 = 段未打开/无效）。盘后 watcher 用它判收盘。"""
        if self._mm is None:
            return 0
        return struct.unpack_from("<q", self._mm, 0)[0]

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

    def layout_version(self) -> int:
        """槽布局版本（0 = 旧写端/未打开；≥2 = 含 open/high/low）。"""
        if self._mm is None:
            return 0
        try:
            return struct.unpack_from("<Q", self._mm, OFF_LAYOUT_VERSION)[0]
        except struct.error:  # 段过小（异常部署）
            return 0

    def has_ohlc(self) -> bool:
        """当前段是否携带当日开/高/低。"""
        return self.layout_version() >= LAYOUT_VERSION_WITH_OHLC

    def has_seal_state(self) -> bool:
        """当前段是否携带首触时间 / 炸板次数（v3）。"""
        return self.layout_version() >= LAYOUT_VERSION_WITH_SEAL_STATE

    @property
    def unique_id(self) -> str:
        """段唯一 id（段重建会变，可作缓存键）。"""
        return self._unique_id

    def read_columns(self, stock_count: int | None = None) -> tuple[list[str], dict]:
        """向量化**列读**：返回 ``(symbols, {列名: ndarray})``，不逐槽组装 dict。

        与 :meth:`read_snapshots` 同一份内存、同一套偏移，只是不做「5226 个 dict」的
        转换：调用方直接拿 ndarray 做掩码/算术，只在真正要写表的那几十~几百行上落成
        Python 值。symbol 与列等长（空槽 symbol 为 ``""``，由调用方按 ``tick_time_ns > 0``
        剔除）。无 numpy 或未 open 时抛 ``RuntimeError``。
        """
        if _np is None:
            raise RuntimeError("numpy 不可用")
        if self._mm is None:
            raise RuntimeError("快照段未打开")
        n = self.stock_count() if stock_count is None else stock_count
        cols = {
            name: _np.ndarray(
                (n,), dtype=dtype, buffer=self._mm, offset=SLOTS_OFFSET + offset, strides=(SLOT_SIZE,)
            )
            for name, (offset, dtype) in COLUMN_LAYOUT.items()
        }
        return self._symbols(n), cols

    # ── 快照 ────────────────────────────────────────────────
    def _symbols(self, stock_count: int) -> list[str]:
        """槽位 → 代码。段生命周期内不变，按 (段名, unique_id, 槽数) 缓存。"""
        key = (self.segment_name, self._unique_id, stock_count)
        cached = _SYM_CACHE.get(key)
        if cached is not None and len(cached) == stock_count:
            return cached
        mm = self._mm
        end = SLOTS_OFFSET + 16
        syms = [
            mm[SLOTS_OFFSET + i * SLOT_SIZE: end + i * SLOT_SIZE]
            .rstrip(b"\x00")
            .decode("utf-8", "replace")
            for i in range(stock_count)
        ]
        if len(_SYM_CACHE) >= _SYM_CACHE_MAX:
            _SYM_CACHE.clear()
        _SYM_CACHE[key] = syms
        return syms

    def read_snapshots(self) -> dict[str, dict]:
        """读取全市场快照，返回 {symbol: {price, pct_chg, ...}}。

        numpy 可用时走**向量化列读**（每列一次 strided view + ``tolist()``，C 循环取数），
        实测 5226 槽 20ms -> 7ms；不可用/段尺寸异常时退回逐槽 struct 路径。
        """
        if self._mm is None:
            return {}
        stock_count = self.stock_count()
        if _np is not None and stock_count > 0:
            try:
                return self._read_np(stock_count)
            except (ValueError, IndexError, BufferError) as exc:  # 段尺寸/映射异常
                logger.debug("snapshot reader: numpy 读失败，回退逐槽: %s", exc)
        return self._read_py(stock_count)

    def _read_np(self, stock_count: int) -> dict[str, dict]:
        mm = self._mm
        n = stock_count

        def col(dtype, offset):
            return _np.ndarray(
                (n,), dtype=dtype, buffer=mm, offset=SLOTS_OFFSET + offset, strides=(SLOT_SIZE,)
            ).tolist()

        price = col(_np.float64, OFF_PRICE)
        pct = col(_np.float64, OFF_PCT_CHG)
        upper_limit = col(_np.float64, OFF_UPPER_LIMIT)
        pre_close = col(_np.float64, OFF_PRE_CLOSE)
        bid_p1 = col(_np.float64, OFF_BID_P1)
        bid_v1 = col(_np.int64, OFF_BID_V1)
        ask_p1 = col(_np.float64, OFF_ASK_P1)
        ask_v1 = col(_np.int64, OFF_ASK_V1)
        sealed = col(_np.uint8, OFF_IS_SEALED)
        seal_state = col(_np.dtype("S32"), OFF_SEAL_STATE)
        seal_amount = col(_np.float64, OFF_SEAL_AMOUNT)
        one_word = col(_np.uint8, OFF_IS_ONE_WORD)
        first_seal_ns = col(_np.int64, OFF_FIRST_SEAL_TIME_NS)
        tick_ns = col(_np.int64, OFF_TICK_TIME_NS)
        bid_p2 = col(_np.float64, OFF_BID_P2)
        bid_v2 = col(_np.int64, OFF_BID_V2)
        ask_p2 = col(_np.float64, OFF_ASK_P2)
        ask_v2 = col(_np.int64, OFF_ASK_V2)
        amount = col(_np.float64, OFF_AMOUNT)
        acc_volume = col(_np.int64, OFF_ACC_VOLUME)
        with_ohlc = self.has_ohlc()
        day_open = col(_np.float64, OFF_OPEN) if with_ohlc else None
        day_high = col(_np.float64, OFF_HIGH) if with_ohlc else None
        day_low = col(_np.float64, OFF_LOW) if with_ohlc else None
        with_seal = self.has_seal_state()
        first_touch_ns = col(_np.int64, OFF_FIRST_TOUCH_TIME_NS) if with_seal else None
        zhaban = col(_np.uint32, OFF_ZHABAN_COUNT) if with_seal else None

        out: dict[str, dict] = {}
        for i, symbol in enumerate(self._symbols(n)):
            if not symbol:
                continue
            out[symbol] = {
                "price": price[i],
                "pct_chg": pct[i],
                "upper_limit": upper_limit[i],
                "pre_close": pre_close[i],
                "bid_p1": bid_p1[i],
                "bid_v1": bid_v1[i],
                "ask_p1": ask_p1[i],
                "ask_v1": ask_v1[i],
                "is_sealed": sealed[i] != 0,
                "seal_state": seal_state[i].rstrip(b"\x00").decode("utf-8", "replace"),
                "seal_amount": seal_amount[i],
                "is_one_word": one_word[i] != 0,
                "first_seal_time": _ns_to_hms(first_seal_ns[i]),
                # issue #55：原始 tick 时间戳 + 二档盘口（竞价/非竞价计算用）
                "tick_time_ns": tick_ns[i],
                "bid_p2": bid_p2[i],
                "bid_v2": bid_v2[i],
                "ask_p2": ask_p2[i],
                "ask_v2": ask_v2[i],
                # 累计成交额/量（元/股）
                "amount": amount[i],
                "acc_volume": acc_volume[i],
                # 当日开/高/低（布局版本 ≥2 才有效，否则 None）
                "open": day_open[i] if with_ohlc else None,
                "high": day_high[i] if with_ohlc else None,
                "low": day_low[i] if with_ohlc else None,
                # 首触时间/炸板次数（布局版本 ≥3 才有效，否则缺失）
                "first_touch_time": _ns_to_hms(int(first_touch_ns[i])) if with_seal else "",
                "zhaban_count": int(zhaban[i]) if with_seal else 0,
            }
        return out

    def _read_py(self, stock_count: int) -> dict[str, dict]:
        out = {}
        with_ohlc = self.has_ohlc()
        with_seal = self.has_seal_state()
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
                # 当日开/高/低（布局版本 ≥2 才有效）
                "open": (struct.unpack_from("<d", self._mm, base + OFF_OPEN)[0]
                         if with_ohlc else None),
                "high": (struct.unpack_from("<d", self._mm, base + OFF_HIGH)[0]
                         if with_ohlc else None),
                "low": (struct.unpack_from("<d", self._mm, base + OFF_LOW)[0]
                        if with_ohlc else None),
                # 首触时间/炸板次数（布局版本 ≥3 才有效）
                "first_touch_time": (
                    _ns_to_hms(struct.unpack_from("<q", self._mm, base + OFF_FIRST_TOUCH_TIME_NS)[0])
                    if with_seal else ""
                ),
                "zhaban_count": (
                    struct.unpack_from("<I", self._mm, base + OFF_ZHABAN_COUNT)[0]
                    if with_seal else 0
                ),
            }
        return out
