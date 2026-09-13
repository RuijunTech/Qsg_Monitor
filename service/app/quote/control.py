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
from .live_json import LiveJsonQuoteSource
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
    """扫描回放根目录，返回有可用 CSV 的交易日（YYYYMMDD），降序。"""
    root = root if root is not None else REPLAY_ROOT
    if not root.exists():
        return []
    dates: list[str] = []
    for child in root.iterdir():
        if not child.is_dir() or not (child.name.isdigit() and len(child.name) == 8):
            continue
        if any((child / f).exists() for f in REPLAY_FILE_CANDIDATES):
            dates.append(child.name)
    return sorted(dates, reverse=True)


def resolve_replay_csv(date: str, root: Path = REPLAY_ROOT) -> Optional[Path]:
    """按候选优先级返回某日期的回放 CSV 路径；找不到返回 None。"""
    day_dir = root / date
    for name in REPLAY_FILE_CANDIDATES:
        candidate = day_dir / name
        if candidate.exists():
            return candidate
    return None


@dataclass
class QuoteModeState:
    """当前运行模式的可读快照（供 /quote/mode 返回）。"""

    mode: str = "live"
    date: str = ""
    speed: float = 0.0
    csv_path: str = ""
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
    def state(self) -> QuoteModeState:
        s = self._state
        rc = self._replay_ctl
        return QuoteModeState(
            mode=s.mode, date=s.date, speed=s.speed, csv_path=s.csv_path,
            running=self._task is not None and not self._task.done(),
            paused=rc.paused if rc is not None else False,
            seeking=rc.is_seeking() if rc is not None else False,
        )

    def _build_source(self, mode: str, date: str, speed: float) -> tuple[QuoteSource, str]:
        """根据模式构建 QuoteSource，返回 (source, csv_path)。"""
        if mode == "replay":
            csv_path = resolve_replay_csv(date, REPLAY_ROOT)
            if csv_path is None:
                raise FileNotFoundError(f"回放数据不存在：{REPLAY_ROOT / date}")
            self._replay_ctl = ReplayControl()
            return CsvReplayQuoteSource(str(csv_path), speed=speed, control=self._replay_ctl), str(csv_path)
        # live
        self._replay_ctl = None
        host = os.getenv("QUOTE_LIVE_HOST", "127.0.0.1")
        port = int(os.getenv("QUOTE_LIVE_PORT", "51567"))
        retry = float(os.getenv("QUOTE_LIVE_RETRY", "5"))
        return LiveJsonQuoteSource(host=host, port=port, retry_delay=retry), ""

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
            source, csv_path = self._build_source(mode, date, speed)
            await self._stop_task()
            # 切换模式时重置快照缓存，避免上一次回放的最新 tick 时间/数据残留。
            self._reset_cache()
            # 回放：按所选交易日加载对应上下文（前一交易日连板集合 + 题材成分）。
            if mode == "replay":
                await self._load_replay_context(date)
            self._source = source
            self._task = asyncio.create_task(self._run(source))
            self._state = QuoteModeState(mode=mode, date=date, speed=speed, csv_path=csv_path)
            logger.info("quote control: 切换到 %s（date=%s speed=%s csv=%s）",
                        mode, date, speed, csv_path)
            return self.state

    async def _load_replay_context(self, trade_date: str) -> None:
        """按回放交易日加载上下文（阻塞调用放到线程避免卡事件循环）。"""
        from ..market.context import load_for_trade_date
        try:
            await asyncio.to_thread(load_for_trade_date, trade_date)
        except Exception:  # noqa: BLE001
            logger.exception("quote control: 加载回放上下文失败 date=%s", trade_date)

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
            # 兼容旧行为：连板判定所需昨日涨停数据在启动时加载。
            from .. import state as app_state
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
                self._state = QuoteModeState(mode="replay", speed=speed, csv_path=csv_env)
            else:
                source, _ = self._build_source("live", "", 0.0)
                self._state = QuoteModeState(mode="live")
            self._source = source
            self._task = asyncio.create_task(self._run(source))
            logger.info("quote control: 初始模式 %s（csv=%s）", self._state.mode, self._state.csv_path)

    async def _run_open_checklist(self, trade_date: str) -> None:
        from ..ops.checklist import run_open_checklist
        try:
            await asyncio.to_thread(run_open_checklist, trade_date)
        except Exception:  # noqa: BLE001
            logger.exception("quote control: 开盘检查清单失败 date=%s", trade_date)

    async def shutdown(self) -> None:
        async with self._lock:
            await self._stop_task()
