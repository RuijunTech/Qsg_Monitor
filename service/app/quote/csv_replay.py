"""CSV 回放行情源：读 quote_export 导出的 tick CSV，按行序回放。"""

import asyncio
import csv
from typing import AsyncIterator

from .models import QuoteTick
from .source import QuoteSource, parse_tick_row


class CsvReplayQuoteSource(QuoteSource):
    def __init__(self, csv_path: str, delay: float = 0.0) -> None:
        self._csv_path = csv_path
        self._delay = delay

    async def stream(self) -> AsyncIterator[QuoteTick]:  # type: ignore[override]
        with open(self._csv_path, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                tick = parse_tick_row(row)
                if tick is None:  # quote_export 每 5 万行插入的重复列头行
                    continue
                yield tick
                if self._delay > 0:
                    await asyncio.sleep(self._delay)
