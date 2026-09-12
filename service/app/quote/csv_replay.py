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


class CsvReplayQuoteSource(QuoteSource):
    def __init__(self, csv_path: str, delay: float = 0.0, speed: float = 0.0) -> None:
        self._csv_path = csv_path
        self._delay = delay
        self._speed = speed

    async def stream(self) -> AsyncIterator[QuoteTick]:  # type: ignore[override]
        prev_ms: int | None = None
        with open(self._csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                tick = parse_tick_row(row)
                if tick is None:  # quote_export 每 5 万行插入的重复列头行
                    continue
                await self._pace(tick, prev_ms)
                cur_ms = parse_tick_time_ms(tick.time)
                if cur_ms is not None:
                    prev_ms = cur_ms
                yield tick

    async def _pace(self, tick: QuoteTick, prev_ms: int | None) -> None:
        """按配置节奏 sleep：speed 优先（按 tick.time 差值 / speed），否则固定 delay。"""
        if self._speed > 0:
            cur_ms = parse_tick_time_ms(tick.time)
            if prev_ms is not None and cur_ms is not None and cur_ms > prev_ms:
                gap = (cur_ms - prev_ms) / 1000.0 / self._speed
                await asyncio.sleep(min(gap, MAX_GAP_SECONDS))
        elif self._delay > 0:
            await asyncio.sleep(self._delay)
