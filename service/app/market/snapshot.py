"""
市场快照模块：per-stock tick 快照缓存 + 三类列表接口

TickSnapshotCache：服务端常驻，每条 tick 更新，O(1) 读写。
所有连接/断开的客户端都能看到相同的最新全貌。
"""
from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..quote.models import QuoteTick

logger = logging.getLogger(__name__)


def _time_to_ns(text: str) -> int:
    """``HH:MM:SS[.mmm]`` → 当日纳秒；非法/空返回 0。"""
    try:
        hms, _, frac = str(text or "").partition(".")
        h, m, s = (int(part) for part in hms.split(":"))
        ms = int((frac + "000")[:3]) if frac else 0
        return ((h * 3600 + m * 60 + s) * 1000 + ms) * 1_000_000
    except (TypeError, ValueError):
        return 0


@dataclass
class StockSnapshot:
    """单只股票的最新 tick 快照，随 tick 到达实时更新。"""
    ts_code:       str
    code:          str          # 6 位纯代码
    time:          str   = ""   # 最新 tick 时间 HH:MM:SS.mmm
    tick_ns:       int   = 0    # 最新 tick 的当日纳秒（board 表落库用，与 shm 快照同口径）
    raw_price:     float = 0.0  # 原始 tick.price（未做竞价对齐；board 入池/竞价金额用）
    price:         float = 0.0  # 最新成交价（连续竞价；竞价窗口对齐到 bid_p1）
    pre_close:     float = 0.0  # 昨收
    open:          float = 0.0  # 今日开盘价
    high:          float = 0.0  # 今日最高成交价（不受集合竞价污染）
    low:           float = 0.0  # 今日最低价
    upper_limit:   float = 0.0  # 涨停价（来自 tick，缓存首次出现的值）
    lower_limit:   float = 0.0
    bid_p1:        float = 0.0  # 买一价
    bid_v1:        int   = 0    # 买一量（股）
    ask_p1:        float = 0.0
    ask_v1:        int   = 0
    bid_p2:        float = 0.0  # 买二价（#49 集合竞价挂单强弱）
    bid_v2:        int   = 0    # 买二量
    ask_p2:        float = 0.0  # 卖二价
    ask_v2:        int   = 0    # 卖二量
    # 衍生字段（每 tick 更新）
    pct_chg:       float = 0.0  # 实时涨幅 %
    amount:        float = 0.0  # 累计成交额（元，tick.acc_turover；看板实时列缓存用）
    seal_amount:   float = 0.0  # 封单金额 = bid_p1 × bid_v1（元）
    is_touched:    bool  = False # 今日曾触板（high >= upper_limit）
    is_sealed:     bool  = False # 当前封板（price >= ul AND bid_v1 > 0）
    is_one_word:   bool  = False # 开盘一字板（open >= upper_limit）
    # 集合竞价挂单强弱（#49，仅 auction_status 时有值）
    pending_vol_spread: int | None   = None  # 挂单量差（bid_v2 - ask_v2）
    pending_amt_spread: float | None = None  # 挂单金额差（万元）
    # 封板状态（来自 SectorEngine realtime cache，可选）
    seal_state:    str   = ""
    # 封板事件字段（由 Rust SealSignal 经共享内存信号更新）
    first_seal_time: str = ""   # 首封时间 HH:MM:SS
    first_touch_time: str = ""  # 首触时间 HH:MM:SS
    zhaban_count:    int = 0    # 炸板次数
    # tick 计数，用于调试
    tick_count:    int   = 0


class TickSnapshotCache:
    """
    服务端常驻的 per-stock tick 快照缓存。

    - 每条 tick 调用 update(tick) 更新
    - 所有客户端共享同一份数据（服务器端单例）
    - get_all() 返回当前全部快照，O(1) per stock
    """

    def __init__(self) -> None:
        self._cache: dict[str, StockSnapshot] = {}  # ts_code → StockSnapshot
        self._ul_cache: dict[str, float] = {}        # code → 首次 upper_limit（当日固定）
        self._open_cache: dict[str, float] = {}      # code → 首次 open（开盘价固定）
        # 最新 tick 的交易所时间（HH:MM:SS.mmm），取所有 tick 中最大值。
        # 回放时代表“回放当前时间”，与浏览器本地时间区分。
        self._latest_tick_time: str = ""
        # board 落库线程（asyncio.to_thread）与行情消费任务并发读写，加锁保护。
        self._lock = threading.RLock()
        # 累计 tick 数（替代外部快照段 Meta 的 tick_count）。
        self._total_ticks: int = 0

    def update(self, tick: "QuoteTick") -> StockSnapshot:
        with self._lock:
            return self._update_locked(tick)

    def _update_locked(self, tick: "QuoteTick") -> StockSnapshot:
        from ..quote.codes import to_ts_code
        ts    = to_ts_code(tick.code)
        code  = tick.code
        # Shanghai Exchange: bid_v1/ask_v1 are 100x inflated, divide by 100
        bv1_raw = int(float(tick.bid_v1)) & 0xFFFFFFFF
        av1_raw = int(float(tick.ask_v1)) & 0xFFFFFFFF
        bv2_raw = int(float(tick.bid_v2)) & 0xFFFFFFFF
        av2_raw = int(float(tick.ask_v2)) & 0xFFFFFFFF
        if ts.endswith('.SH'):
            bv1 = bv1_raw // 100
            av1 = av1_raw // 100
            bv2 = bv2_raw // 100
            av2 = av2_raw // 100
        else:
            bv1 = bv1_raw
            av1 = av1_raw
            bv2 = bv2_raw
            av2 = av2_raw

        # 涨停价首次出现后固定（不随 tick 变化）
        if tick.upper_limit > 0 and code not in self._ul_cache:
            self._ul_cache[code] = tick.upper_limit
        ul = self._ul_cache.get(code, tick.upper_limit)

        # 开盘价：首次 open > 0 时固定
        if tick.open > 0 and code not in self._open_cache:
            self._open_cache[code] = tick.open
        open_px = self._open_cache.get(code, tick.open)

        # 实时价格（连续竞价用 price，集合竞价用 bid_p1 估算）
        # 收盘集合竞价（14:57-15:00）：price 冻结，用 bid_p1
        tick_time = tick.time[:8]
        is_auction = ("09:15:00" <= tick_time < "09:30:00") or ("14:57:00" <= tick_time < "15:00:01")
        if is_auction:
            price = tick.bid_p1 if tick.bid_p1 > 0 else tick.price
        else:
            price = tick.price if tick.price > 0 else tick.bid_p1

        # 衍生
        pct_chg     = (price / tick.pre_close - 1) * 100 if tick.pre_close > 0 else 0.0
        is_touched  = tick.high >= ul > 0
        is_sealed   = (tick.price >= ul > 0) and (bv1 > 0)
        seal_amount = tick.bid_p1 * bv1 if is_sealed else 0.0
        is_one_word = (open_px >= ul > 0)

        # 集合竞价挂单强弱（#49）
        pending_vol_spread: int | None = None
        pending_amt_spread: float | None = None
        if is_auction and tick.bid_p1 == tick.ask_p1 == ul > 0:
            # 集合竞价涨停：买一 = 卖一 = 涨停价
            # 使用买一+买二 vs 卖一+卖二 计算强弱
            pending_vol_spread = (bv1 + bv2) - (av1 + av2)
            # 金额差（万元）= (买一价*买一量 + 买二价*买二量) - (卖一价*卖一量 + 卖二价*卖二量)
            bid_amt = (tick.bid_p1 * bv1 + tick.bid_p2 * bv2) / 10000
            ask_amt = (tick.ask_p1 * av1 + tick.ask_p2 * av2) / 10000
            pending_amt_spread = bid_amt - ask_amt

        if ts not in self._cache:
            self._cache[ts] = StockSnapshot(ts_code=ts, code=code)

        snap = self._cache[ts]
        snap.time         = tick.time
        snap.tick_ns      = _time_to_ns(tick.time)
        snap.raw_price    = float(tick.price or 0.0)
        snap.price        = price
        snap.pre_close    = tick.pre_close
        snap.open         = open_px
        snap.high         = max(snap.high, tick.high)  # 累计最高
        snap.low          = tick.low if snap.low == 0 else min(snap.low, tick.low)
        snap.upper_limit  = ul
        snap.lower_limit  = tick.lower_limit
        snap.bid_p1       = tick.bid_p1
        snap.bid_v1       = bv1
        snap.ask_p1       = tick.ask_p1
        snap.ask_v1       = av1
        snap.bid_p2       = tick.bid_p2
        snap.bid_v2       = bv2
        snap.ask_p2       = tick.ask_p2
        snap.ask_v2       = av2
        snap.pct_chg      = round(pct_chg, 2)
        snap.amount       = float(tick.acc_turover or 0.0)
        snap.seal_amount  = seal_amount
        snap.is_touched   = is_touched
        snap.is_sealed    = is_sealed
        snap.is_one_word  = is_one_word
        snap.pending_vol_spread = pending_vol_spread
        snap.pending_amt_spread = pending_amt_spread
        snap.tick_count  += 1
        self._total_ticks += 1

        # 记录全局最新 tick 时间（取最大，避免乱序 tick 回跳）
        if tick.time and tick.time > self._latest_tick_time:
            self._latest_tick_time = tick.time

        return snap

    def get(self, ts_code: str) -> StockSnapshot | None:
        with self._lock:
            return self._cache.get(ts_code)

    def get_or_create(self, ts_code: str) -> StockSnapshot:
        """获取或创建占位快照（信号驱动更新时用，可能先于 tick 到达）。"""
        with self._lock:
            if ts_code not in self._cache:
                code = ts_code.split('.')[0]
                self._cache[ts_code] = StockSnapshot(ts_code=ts_code, code=code)
            return self._cache[ts_code]

    def get_all(self) -> dict[str, StockSnapshot]:
        """返回当前所有快照（只读视图）。"""
        with self._lock:
            return dict(self._cache)

    def board_snapshots(self) -> list[tuple]:
        """board 6 张表落库用的最小字段快照（锁内拷贝，避免跨线程读到半更新对象）。

        返回 ``(ts_code, tick_ns, raw_price, pre_close, amount, bid_p1, bid_v1, upper_limit)``。
        这是唯一给 board 的字段集：原始 last_price + 竞价 bid_p1/bid_v1，口径与
        原 shm 快照段逐字段一致。
        """
        with self._lock:
            return [
                (
                    ts_code,
                    snap.tick_ns,
                    snap.raw_price,
                    snap.pre_close,
                    snap.amount,
                    snap.bid_p1,
                    snap.bid_v1,
                    snap.upper_limit,
                )
                for ts_code, snap in self._cache.items()
                if snap.tick_ns > 0
            ]

    @property
    def latest_tick_time(self) -> str:
        """最新 tick 的交易所时间；尚无 tick 时为空串。"""
        return self._latest_tick_time

    @property
    def total_ticks(self) -> int:
        """累计 tick 数（单调递增；board 用来判断“有没有新行情”）。"""
        return self._total_ticks

    def reset(self) -> None:
        """日初清空（每日 09:00 前调用）。"""
        with self._lock:
            self._cache.clear()
            self._ul_cache.clear()
            self._open_cache.clear()
            self._latest_tick_time = ""
            self._total_ticks = 0

    @property
    def count(self) -> int:
        return len(self._cache)
