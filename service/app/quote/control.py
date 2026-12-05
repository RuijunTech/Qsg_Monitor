"""行情运行控制器：管理 tick 消费任务的生命周期，支持运行时热切换。

模式：
  - live   ：实时 JSON 流（生产/交易时段）。
  - replay ：回放某交易日的 CSV，可指定加速倍率。

切换时停掉当前任务、按新参数重建 QuoteSource、重启任务。tick 到达后同时驱动
三条件报警、market 快照缓存、题材引擎（与旧 lifespan 行为一致）。
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .csv_replay import CsvReplayQuoteSource, ReplayControl, parse_tick_time_ms
from . import trade_calendar
from .mdbx_source import MDBX_ROOT, MdbxQuoteSource, MdbxReplaySource
from .prev_limit import load_prev_limit_up
from .source import QuoteSource

logger = logging.getLogger(__name__)

# 回放 CSV 根目录：<root>/<YYYYMMDD>/<file>
REPLAY_ROOT = Path(os.getenv("QUOTE_REPLAY_ROOT", "/nas/qsg_monitor/csv/live-quote"))
# 回放文件优先级：全量 tick 优先（支持全市场回放），无则退回涨停子集。
REPLAY_FILE_CANDIDATES = ("tick.csv", "limit_tick.csv", "tick_100k.csv")

VALID_MODES = ("live", "replay")


def _normalize_time(t: str) -> str:
    """把 HH:MM / HH:MM:SS 补全为 HH:MM:SS.000 供 parse_tick_time_ms 解析。"""
    t = t.strip()
    parts = t.split(":")
    if len(parts) == 2:
        return f"{parts[0]}:{parts[1]}:00.000"
    if len(parts) == 3 and "." not in parts[2]:
        return f"{t}.000"
    return t


def list_replay_dates(root: Path | None = None) -> list[str]:
    """扫描 MDBX 行情库根目录，返回有数据的交易日（YYYYMMDD），降序。

    扫描结果同步存 SQLite（mdbx_dates 表），方便后续调用（回放查询可用日期）。
    """
    root = root if root is not None else Path(MDBX_ROOT)
    if not root.exists():
        return []
    dates: list[str] = []
    for child in root.iterdir():
        if not child.is_dir() or not (child.name.isdigit() and len(child.name) == 8):
            continue
        if (child / "mdbx.dat").exists():
            dates.append(child.name)
    try:
        _save_mdbx_dates(root, dates)
    except Exception as exc:  # noqa: BLE001
        # 落库只是缓存（mdbx_dates 表），失败不应拖垮日期列表查询
        logger.warning("list_replay_dates: mdbx_dates 落库失败(%s)，仅返回内存结果", exc)
    return sorted(dates, reverse=True)


def _save_mdbx_dates(root: Path, dates: list[str]) -> None:
    """把本地可用的 MDBX 日期存 SQLite（mdbx_dates 表，UPSERT）。"""
    import sqlite3
    from datetime import datetime
    from zoneinfo import ZoneInfo
    from pathlib import Path as _Path

    db = _Path(os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db"))
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db), timeout=30)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS mdbx_dates ("
            "date TEXT PRIMARY KEY, db_path TEXT, size_mb REAL, updated_at TEXT)"
        )
        now = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat()
        for d in dates:
            mdbx = root / d / "mdbx.dat"
            size_mb = round(mdbx.stat().st_size / 1024 / 1024, 1) if mdbx.exists() else 0.0
            conn.execute(
                "INSERT OR REPLACE INTO mdbx_dates (date, db_path, size_mb, updated_at) "
                "VALUES (?, ?, ?, ?)",
                (d, str(root / d), size_mb, now),
            )
        conn.commit()
    finally:
        conn.close()


def resolve_replay_csv(date: str, root: Path = REPLAY_ROOT) -> tuple[Optional[Path], str]:
    """按候选优先级返回某日期的回放 CSV 路径；找不到返回 None。
    
    Returns:
        (csv_path, data_type):
            - (path, "full"): 全市场数据 (tick.csv)
            - (path, "limit_only"): 仅涨停股票 (limit_tick.csv)
            - (path, "test"): 测试数据 (tick_100k.csv)
            - (None, "missing"): 数据不存在
    """
    day_dir = root / date
    
    # 1. 优先：全市场数据
    tick_csv = day_dir / "tick.csv"
    if tick_csv.exists():
        logger.info(f"✅ 使用全市场数据: {tick_csv} (size={tick_csv.stat().st_size / 1024 / 1024:.1f}MB)")
        return tick_csv, "full"
    
    # 2. 降级：仅涨停股票
    limit_tick_csv = day_dir / "limit_tick.csv"
    if limit_tick_csv.exists():
        logger.warning(
            f"⚠️  降级到涨停股票数据: {limit_tick_csv} "
            f"(size={limit_tick_csv.stat().st_size / 1024 / 1024:.1f}MB, 全市场数据 {tick_csv} 不存在)"
        )
        return limit_tick_csv, "limit_only"
    
    # 3. 测试数据
    test_csv = day_dir / "tick_100k.csv"
    if test_csv.exists():
        logger.warning(
            f"⚠️  使用测试数据: {test_csv} "
            f"(size={test_csv.stat().st_size / 1024 / 1024:.1f}MB, 仅前10万条)"
        )
        return test_csv, "test"
    
    # 4. 完全失败
    logger.error(f"❌ 回放数据不存在: {date}, 目录={day_dir}")
    return None, "missing"


@dataclass
class QuoteModeState:
    """当前运行模式的可读快照（供 /quote/mode 返回）。"""

    mode: str = "live"
    date: str = ""
    speed: float = 0.0
    csv_path: str = ""
    data_type: str = "unknown"  # "full" | "limit_only" | "test" | "missing" | "live"
    running: bool = False
    paused: bool = False
    seeking: bool = False


class QuoteControl:
    """持有 tick 消费任务，支持运行时切换 live/replay。

    consume: 单个 tick 的处理回调（三条件 + 快照 + 题材），由 main 注入以复用现有逻辑。
    """

    def __init__(self, consume: Callable[[object], None]) -> None:
        self._consume = consume
        self._task: Optional[asyncio.Task] = None
        self._source: Optional[QuoteSource] = None
        self._state = QuoteModeState()
        self._lock = asyncio.Lock()
        self._replay_ctl: Optional[ReplayControl] = None

    @property
    def trade_date(self) -> str:
        """当前交易日（热路径专用：不分配 `QuoteModeState`）。"""
        return self._state.date

    @property
    def state(self) -> QuoteModeState:
        s = self._state
        rc = self._replay_ctl
        return QuoteModeState(
            mode=s.mode, date=s.date, speed=s.speed, csv_path=s.csv_path,
            # data_type 必须透传：main.py 用它在启动 signal_ingest 时判断
            # 「本模式是否需要 tick 流」（live/mdbx = 需要，CSV 回放 = 不需要）。
            data_type=s.data_type,
            running=self._task is not None and not self._task.done(),
            paused=rc.paused if rc is not None else False,
            seeking=rc.is_seeking() if rc is not None else False,
        )

    def _build_source(self, mode: str, date: str, speed: float) -> tuple[QuoteSource, str, str]:
        """根据模式构建 QuoteSource，返回 (source, csv_path, data_type)。

        合并后 tick 流由因子宿主（SignalIngestManager）提供，本方法只订阅，
        不再 spawn quote_live（见 docs/plan_merge_quote_live_into_host.md）。
        """
        # 延迟导入避免模块级循环依赖（与 main.py 的装配顺序一致）。
        from .. import state as app_state

        feed = app_state.signal_ingest
        if mode == "replay":
            # 从 MDBX 落地库回放（与 live 同源，保证实时/回放一致）
            mdbx_dir = os.path.join(MDBX_ROOT, date)
            if not os.path.isdir(mdbx_dir) or not os.path.isfile(os.path.join(mdbx_dir, "mdbx.dat")):
                raise FileNotFoundError(f"回放数据不存在：{mdbx_dir}")
            self._replay_ctl = ReplayControl()
            return (
                MdbxReplaySource(date=date, speed=speed, control=self._replay_ctl, feed=feed),
                mdbx_dir,
                "mdbx",
            )
        # live: 订阅因子宿主的 tick 出口（宿主由 SignalIngestManager 拉起）。
        self._replay_ctl = None
        return MdbxQuoteSource(date=trade_calendar.today_str(), feed=feed), "", "live"

    @staticmethod
    def _live_trade_date_or_idle() -> Optional[str]:
        """live 自动启动前的交易日判定。

        - 交易日 → 返回日期
        - 非交易日 → None（决定 1：不进入等待）
        - 日历查询失败 → 整个进程退出（Q1 甲）
        """
        return trade_calendar.live_trade_date_or_die()

    @staticmethod
    def _today() -> str:
        """今日交易日日期（Asia/Shanghai），用于定位当日 MDBX 库。"""
        return trade_calendar.today_str()

    @staticmethod
    def _date_from_path(path: str) -> str:
        """从回放 CSV 路径里推断交易日（取第一个形如 YYYYMMDD 的路径段）。

        如 ``.../data/replay/20260910/limit_tick.csv`` → ``"20260910"``；识别不到返回 ``""``。
        """
        for part in Path(path).parts:
            if len(part) == 8 and part.isdigit():
                return part
        return ""

    async def _run(self, source: QuoteSource) -> None:
        async for tick in source.stream():
            try:
                self._consume(tick)
            except Exception:  # noqa: BLE001
                logger.exception("quote control: consume 失败")

    async def _stop_task(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        self._task = None
        self._source = None

    def _reset_cache(self) -> None:
        """模式切换时清空 market 快照缓存（含 latest_tick_time）。"""
        try:
            from ..market import state as market_state
            market_state.tick_cache.reset()
        except Exception:  # noqa: BLE001
            logger.warning("quote control: 重置快照缓存失败")
    
    def _persist_state(self) -> None:
        """持久化当前状态到 SQLite。"""
        try:
            from .state_store import quote_state_store
            quote_state_store.save_state(
                mode=self._state.mode,
                date=self._state.date,
                speed=self._state.speed,
                csv_path=self._state.csv_path,
                data_type=self._state.data_type,
                running=self._state.running,
                paused=self._state.paused,
                latest_tick_time=""  # 将在定期更新
            )
        except Exception:  # noqa: BLE001
            logger.warning("quote control: 持久化状态失败")

    async def switch(self, mode: str, date: str = "", speed: float = 0.0) -> QuoteModeState:
        """运行时切换模式。live 忽略 date/speed；replay 需要 date（有对应 CSV）。"""
        if mode not in VALID_MODES:
            raise ValueError(f"未知模式：{mode}（应为 {VALID_MODES}）")
        if mode == "replay":
            if not (date.isdigit() and len(date) == 8):
                raise ValueError(f"回放日期非法：{date!r}（应为 YYYYMMDD）")
            if speed < 0:
                raise ValueError(f"加速倍率非法：{speed}")
        async with self._lock:
            if mode == "live":
                # 决定 1：非交易日不进入门闩等待；Q1 甲：日历查询失败即退出进程
                if self._live_trade_date_or_idle() is None:
                    await self._stop_task()
                    self._reset_cache()
                    self._state = QuoteModeState(mode="live", data_type="non_trading_day")
                    self._persist_state()
                    return self.state
            source, csv_path, data_type = self._build_source(mode, date, speed)
            await self._stop_task()
            # 切换模式时重置快照缓存，避免上一次回放的最新 tick 时间/数据残留。
            self._reset_cache()
            # 回放：按所选交易日加载对应上下文（前一交易日连板集合 + 题材成分）。
            if mode == "replay":
                # 重置竞价内存/落库门闩并清当日 auction_limit（旧 live 源此时已停止）：
                # 避免初始 live 阶段的空 flush 把日期记入 _flushed_dates，导致回放落库被跳过。
                from ..market.auction import reset_auction_state

                await asyncio.to_thread(reset_auction_state, date)
                await self._load_replay_context(date)
            self._source = source
            self._task = asyncio.create_task(self._run(source))
            self._state = QuoteModeState(mode=mode, date=date, speed=speed, csv_path=csv_path, data_type=data_type)
            
            # 持久化状态
            self._persist_state()
            
            logger.info("quote control: 切换到 %s（date=%s speed=%s csv=%s data_type=%s）",
                        mode, date, speed, csv_path, data_type)
            return self.state

    async def _load_replay_context(self, trade_date: str) -> None:
        """按回放交易日加载上下文（阻塞调用放到线程避免卡事件循环）。"""
        from ..market.context import load_for_trade_date
        try:
            await asyncio.to_thread(load_for_trade_date, trade_date)
        except Exception:  # noqa: BLE001
            logger.exception("quote control: 加载回放上下文失败 date=%s", trade_date)
        # 看板排除名单（ST / 退市整理）按回放日拉取一次：名称必须用当日名称，
        # 不能用 stock_basic 的“今天”快照（见 board.exclusion_refresh）。
        from ..board import exclusion_refresh
        try:
            await asyncio.to_thread(exclusion_refresh.refresh_for, trade_date, "replay")
        except Exception:  # noqa: BLE001
            logger.exception("quote control: 加载回放排除名单失败 date=%s", trade_date)
        # 昨日池今日：预热历史缓存（kline 回退首次查询较慢），避免回放首帧卡住。
        from ..board import prev_pool
        try:
            await asyncio.to_thread(prev_pool.prewarm, trade_date)
        except Exception:  # noqa: BLE001
            logger.exception("quote control: 预热昨日池今日失败 date=%s", trade_date)

    async def pause(self) -> QuoteModeState:
        """暂停回放（仅 replay 有效）。"""
        if self._replay_ctl is not None:
            self._replay_ctl.pause()
        return self.state

    async def resume(self) -> QuoteModeState:
        """继续回放。"""
        if self._replay_ctl is not None:
            self._replay_ctl.resume()
        return self.state

    async def seek(self, target_time: str) -> QuoteModeState:
        """极速快进到指定时刻（HH:MM 或 HH:MM:SS）后自动暂停（仅 replay）。"""
        if self._replay_ctl is None:
            raise ValueError("当前非回放模式，不支持快进")
        target_ms = parse_tick_time_ms(_normalize_time(target_time))
        if target_ms is None:
            raise ValueError(f"目标时刻非法：{target_time!r}（应为 HH:MM 或 HH:MM:SS）")
        self._replay_ctl.seek(target_ms)
        return self.state

    async def start_initial(self) -> None:
        """按环境变量决定启动模式（兼容旧 .env）：有 QUOTE_REPLAY_CSV → replay，否则 live。"""
        csv_env = os.getenv("QUOTE_REPLAY_CSV")
        prev_date = os.getenv("QUOTE_PREV_DATE")
        if prev_date:
            # main lifespan 已从 stock_last_limit 装载首板/连板状态（含停牌 carry）；
            # 只有该状态为空（旧测试/独立启动）才回退到 Tushare 昨日涨停集合。
            from .. import state as app_state
            from ..market import state as market_state

            if not market_state.prev_limit_state:
                try:
                    app_state.quote_engine.set_prev_limit_up(load_prev_limit_up(prev_date))
                except Exception:  # noqa: BLE001
                    logger.warning("quote control: 加载昨日涨停失败 prev_date=%s", prev_date)

        # 开盘检查清单（异步调用，不阻塞启动）
        today = os.getenv("SECTOR_TODAY", "")
        if today:
            asyncio.create_task(self._run_open_checklist(today))

        async with self._lock:
            if csv_env and Path(csv_env).exists():
                speed = float(os.getenv("QUOTE_REPLAY_SPEED", "0"))
                delay = float(os.getenv("QUOTE_REPLAY_DELAY", "0"))
                source: QuoteSource = CsvReplayQuoteSource(csv_env, delay=delay, speed=speed)
                # 与 switch("replay", date) 对齐：带上回放日，并按回放日加载上下文
                # （前一交易日连板集合 + 题材引擎 + daily_limit/consecutive_board 落库）。
                # 否则 _current_trade_date() 会回落“日历今天”，把历史回放数据写到今天。
                replay_date = os.getenv("QUOTE_REPLAY_DATE", "").strip() or self._date_from_path(csv_env)
                if replay_date:
                    from ..board.sources import reset_board_snapshots
                    from ..market.auction import reset_auction_state

                    await asyncio.to_thread(reset_board_snapshots, replay_date)
                    await asyncio.to_thread(reset_auction_state, replay_date)
                    await self._load_replay_context(replay_date)
                else:
                    logger.warning(
                        "quote control: env 回放无法识别交易日（csv=%s），将按日历今天记账", csv_env
                    )
                self._state = QuoteModeState(
                    mode="replay", date=replay_date, speed=speed, csv_path=csv_env, data_type="env"
                )
            else:
                # 决定 1：非交易日 live 链路不启动（replay 不受影响，见 Q2）
                if self._live_trade_date_or_idle() is None:
                    self._state = QuoteModeState(mode="live", data_type="non_trading_day")
                    logger.info("quote control: 初始 live 但今日非交易日，tick 链路不启动")
                    return
                source, _, data_type = self._build_source("live", "", 0.0)
                self._state = QuoteModeState(mode="live", data_type=data_type)
            self._source = source
            self._task = asyncio.create_task(self._run(source))
            logger.info("quote control: 初始模式 %s（date=%s csv=%s data_type=%s）",
                        self._state.mode, self._state.date, self._state.csv_path, self._state.data_type)

    async def _run_open_checklist(self, trade_date: str) -> None:
        from ..ops.checklist import run_open_checklist
        try:
            await asyncio.to_thread(run_open_checklist, trade_date)
        except Exception:  # noqa: BLE001
            logger.exception("quote control: 开盘检查清单失败 date=%s", trade_date)

    async def shutdown(self) -> None:
        async with self._lock:
            await self._stop_task()
