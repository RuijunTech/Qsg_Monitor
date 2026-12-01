"""MDBX tick 消费（数据由因子宿主 qsg-signal-live 统一提供）。

背景（见 ``docs/plan_merge_quote_live_into_host.md``）：原先本模块自己 spawn
Rust ``quote_live`` 子进程，与因子链各读一遍 MDBX。合并后由**因子宿主**
（``SignalIngestManager`` 拉起）在读线程里按 ``quote_live`` 协议把 tick 写到
stdout，本模块只做「订阅 → 解析 → 节流落游标 → 产出 QuoteTick」：

    /srv/quote/data/<YYYYMMDD>/mdbx.dat
        -> qsg-signal-live 读线程（唯一读者）
        -> stdout JSON Lines（quote_live 协议）
        -> SignalIngestManager.subscribe_ticks()
        -> MdbxQuoteSource / MdbxReplaySource  (本模块)
        -> QuoteControl._consume

进程拉起/门闩/退避统一由 ``SignalIngestManager`` 负责；本模块不再 spawn。
回放的配速/暂停/快进仍在这里（宿主回放时 ``--speed 0``，管道背压即节流）。
"""

import asyncio
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import AsyncIterator, Optional
from zoneinfo import ZoneInfo

from . import trade_calendar
from .csv_replay import MAX_GAP_SECONDS, ReplayControl, parse_tick_time_ms
from .gate import MDBX_ROOT
from .models import QuoteTick
from .source import QuoteSource, parse_mdbx_line

logger = logging.getLogger(__name__)

# MDBX 数据根目录由 gate 模块统一持有，这里 re-export（既有引用/测试依赖此名字）

# 游标持久化文件（SQLite，独立于 quote_state，避免语义混淆）
CURSOR_DB = os.getenv(
    "QUOTE_CURSOR_DB",
    "/nas/qsg_monitor/state/mdbx_cursor.db",
)

# 每消费多少条持久化一次游标（避免每条都写 SQLite）
PERSIST_EVERY = 1000


class MdbxCursorStore:
    """MDBX 消费游标持久化（按交易日记录 next_recv_idx）。"""

    def __init__(self, db_path: str = CURSOR_DB) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30)
        return conn

    def _init_db(self) -> None:
        with self._conn() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS mdbx_cursor (
                    date TEXT PRIMARY KEY,
                    next_recv_idx INTEGER NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            conn.commit()

    def load(self, date: str) -> int:
        """读取某交易日的游标；无记录返回 1（从头开始）。"""
        try:
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT next_recv_idx FROM mdbx_cursor WHERE date = ?", (date,)
                ).fetchone()
            if row:
                return int(row[0])
            return 1
        except Exception as exc:  # noqa: BLE001
            logger.warning("mdbx cursor: 读取游标失败(%s)，默认从 1 开始", exc)
            return 1

    def save(self, date: str, next_recv_idx: int) -> None:
        """保存某交易日的游标。"""
        try:
            with self._conn() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO mdbx_cursor (date, next_recv_idx, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (date, next_recv_idx, datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()),
                )
                conn.commit()
        except Exception as exc:  # noqa: BLE001
            logger.warning("mdbx cursor: 保存游标失败(%s)", exc)


class _HostTickBase(QuoteSource):
    """订阅因子宿主 stdout 的公共部分：解析 + 游标落库。"""

    def __init__(
        self,
        date: str,
        feed,
        cursor_store: Optional[MdbxCursorStore] = None,
    ) -> None:
        self._date = date
        self._db_dir = os.path.join(MDBX_ROOT, date)
        self._feed = feed
        self._cursor_store = cursor_store or MdbxCursorStore()

    @property
    def db_dir(self) -> str:
        return self._db_dir

    async def _lines(self) -> AsyncIterator[QuoteTick]:
        """订阅宿主 tick 流 → QuoteTick（游标每 PERSIST_EVERY 条落一次）。"""
        if self._feed is None:
            logger.error("mdbx source: 未注入 tick 宿主管家（SignalIngestManager）")
            return
        cursor = self._cursor_store.load(self._date)
        emitted = 0
        try:
            async for raw in self._feed.subscribe_ticks():
                if not raw:
                    continue
                tick = parse_mdbx_line(raw)  # bytes 直传：jiter 免一次 decode
                if tick is None:
                    continue
                cursor = tick.recv_idx + 1
                emitted += 1
                if emitted % PERSIST_EVERY == 0:
                    self._cursor_store.save(self._date, cursor)
                yield tick
        finally:
            if cursor > 0:
                self._cursor_store.save(self._date, cursor)
            logger.info(
                "mdbx source: tick 订阅结束，累计消费 %d 条，游标=%d", emitted, cursor
            )


class MdbxQuoteSource(_HostTickBase):
    """live：消费当日 MDBX tick（由因子宿主 stdout 提供）。

    进程生命周期、当日门闩、崩溃退避都由 ``SignalIngestManager`` 管理；
    宿主重启后订阅会自动续上（同一队列），并按决策 2 从当日第一条重放
    （看板全天快进，见 ``docs/plan_merge_quote_live_into_host.md`` §1）。
    """

    async def stream(self) -> AsyncIterator[QuoteTick]:  # type: ignore[override]
        if trade_calendar.cached_verdict(self._date) is False:
            logger.info("mdbx source: %s 非交易日，live 不启动", self._date)
            return
        logger.info("mdbx source: 订阅宿主 tick 流 db=%s", self._db_dir)
        async for tick in self._lines():
            yield tick


class MdbxReplaySource(_HostTickBase):
    """replay：回放某交易日 tick（宿主以 ``--catchup --speed 0`` 全速读）。

    配速/暂停/快进仍由 Python 侧控制（与 CSV 回放一致）：
    - 宿主不配速，管道背压即节流；
    - ``wait_if_paused`` / ``_pace`` / ``reached_seek`` 逻辑与合并前完全相同。
    """

    def __init__(
        self,
        date: str,
        delay: float = 0.0,
        speed: float = 0.0,
        control: "ReplayControl | None" = None,
        feed=None,
    ) -> None:
        super().__init__(date=date, feed=feed)
        self._delay = delay
        self._speed = speed
        self._control = control

    async def stream(self) -> AsyncIterator[QuoteTick]:  # type: ignore[override]
        logger.info(
            "mdbx replay: 订阅宿主 tick 流 db=%s speed=%s delay=%s",
            self._db_dir, self._speed, self._delay,
        )
        prev_ms: int | None = None
        async for tick in self._lines():
            cur_ms = parse_tick_time_ms(tick.time)
            if self._control is not None:
                await self._control.wait_if_paused()
            await self._pace(prev_ms, cur_ms)
            if cur_ms is not None:
                prev_ms = cur_ms
            yield tick
            if self._control is not None:
                self._control.reached_seek(cur_ms)

    async def _pace(self, prev_ms: int | None, cur_ms: int | None) -> None:
        """按配置节奏 sleep；快进（seeking）时不 sleep（极速）。与 CSV 回放一致。"""
        if self._control is not None and self._control.is_seeking():
            return
        if self._speed > 0:
            if prev_ms is not None and cur_ms is not None and cur_ms > prev_ms:
                gap = (cur_ms - prev_ms) / 1000.0 / self._speed
                await asyncio.sleep(min(gap, MAX_GAP_SECONDS))
        elif self._delay > 0:
            await asyncio.sleep(self._delay)
