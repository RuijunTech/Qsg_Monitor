"""CSV 回放行情源：读 quote_export 导出的 tick CSV，按行序回放。

支持两种节奏：
  - delay > 0：每 tick 固定间隔（旧行为，保留兼容）。
  - speed > 0：按相邻 tick 的 tick.time 时间差 / speed 还原盘中真实节奏
    （集合竞价→连续竞价的密度变化），speed 为加速倍率（2=2倍速）。
  - 两者都为 0：全速回放（不 sleep）。
speed 优先于 delay。
"""

import asyncio
import csv
from typing import AsyncIterator

from .models import QuoteTick
from .source import QuoteSource, parse_tick_row

# tick.time 形如 "09:30:01.500"，解析为当日毫秒数用于计算相邻间隔。
_MS_PER_HOUR = 3600_000
_MS_PER_MIN = 60_000
_MS_PER_SEC = 1000
# 跨越午间休市（11:30→13:00）等大间隔时，最多 sleep 这么久，避免回放长时间空等。
MAX_GAP_SECONDS = 3.0


def parse_tick_time_ms(t: str) -> int | None:
    """把 'HH:MM:SS.mmm' 解析为当日毫秒数；无法解析返回 None。"""
    try:
        hms, _, frac = t.partition(".")
        parts = hms.split(":")
        if len(parts) != 3:
            return None
        h, m, s = int(parts[0]), int(parts[1]), int(parts[2])
        ms = int((frac + "000")[:3]) if frac else 0
        return h * _MS_PER_HOUR + m * _MS_PER_MIN + s * _MS_PER_SEC + ms
    except (ValueError, IndexError):
        return None


class ReplayControl:
    """回放运行时控制（暂停/继续 + 极速快进到指定时刻）。

    - paused：暂停时 source 阻塞在 wait_if_paused，不再吐 tick。
    - seek_to_ms：目标时刻（当日毫秒）；未达时 source 极速回放（不 sleep），
      到达后自动暂停。“快进到某时刻”用回放而非直提，保证中途状态正确。
    """

    def __init__(self) -> None:
        self._resume = asyncio.Event()
        self._resume.set()  # 默认非暂停
        self.seek_to_ms: int | None = None

    @property
    def paused(self) -> bool:
        return not self._resume.is_set()

    def pause(self) -> None:
        self._resume.clear()

    def resume(self) -> None:
        self.seek_to_ms = None
        self._resume.set()

    def seek(self, target_ms: int) -> None:
        """设定极速快进目标；同时解除暂停以便 source 开始推进。"""
        self.seek_to_ms = target_ms
        self._resume.set()

    async def wait_if_paused(self) -> None:
        await self._resume.wait()

    def is_seeking(self) -> bool:
        return self.seek_to_ms is not None

    def reached_seek(self, cur_ms: int | None) -> bool:
        """当前 tick 是否已到达/越过快进目标；到达则暂停并清除目标。"""
        if self.seek_to_ms is None or cur_ms is None:
            return False
        if cur_ms >= self.seek_to_ms:
            self.seek_to_ms = None
            self._resume.clear()  # 到达目标后自动暂停
            return True
        return False


class CsvReplayQuoteSource(QuoteSource):
    def __init__(
        self, csv_path: str, delay: float = 0.0, speed: float = 0.0,
        control: "ReplayControl | None" = None,
    ) -> None:
        self._csv_path = csv_path
        self._delay = delay
        self._speed = speed
        self._control = control

    async def stream(self) -> AsyncIterator[QuoteTick]:  # type: ignore[override]
        prev_ms: int | None = None
        with open(self._csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                tick = parse_tick_row(row)
                if tick is None:  # quote_export 每 5 万行插入的重复列头行
                    continue
                cur_ms = parse_tick_time_ms(tick.time)
                # 暂停：阻塞到被 resume/seek 唤醒
                if self._control is not None:
                    await self._control.wait_if_paused()
                await self._pace(tick, prev_ms, cur_ms)
                if cur_ms is not None:
                    prev_ms = cur_ms
                yield tick
                # 快进到达目标时刻：本 tick 已吐出，随即自动暂停
                if self._control is not None:
                    self._control.reached_seek(cur_ms)

    async def _pace(self, tick: QuoteTick, prev_ms: int | None, cur_ms: int | None) -> None:
        """按配置节奏 sleep；快进（seeking）时不 sleep（极速）。"""
        if self._control is not None and self._control.is_seeking():
            return
        if self._speed > 0:
            if prev_ms is not None and cur_ms is not None and cur_ms > prev_ms:
                gap = (cur_ms - prev_ms) / 1000.0 / self._speed
                await asyncio.sleep(min(gap, MAX_GAP_SECONDS))
        elif self._delay > 0:
            await asyncio.sleep(self._delay)
