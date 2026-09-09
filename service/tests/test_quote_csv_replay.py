"""QuoteSource 抽象接口 + CSV 回放源测试。"""

from pathlib import Path

import pytest

from app.quote.csv_replay import CsvReplayQuoteSource
from app.quote.source import parse_tick_row
from app.quote.models import QuoteTick

FIXTURE = Path(__file__).parent / "fixtures" / "quote_ticks_sample.csv"


def test_parse_tick_row_maps_columns():
    row = {"code": "000523", "time": "10:47:03.000", "price": "4.3600",
           "pre_close": "3.9600", "open": "4.3600", "high": "4.3600",
           "low": "4.3000", "upper_limit": "4.3600", "lower_limit": "3.1700",
           "recv_idx": "42"}
    tick = parse_tick_row(row)
    assert isinstance(tick, QuoteTick)
    assert tick.code == "000523"
    assert tick.price == 4.36
    assert tick.recv_idx == 42


@pytest.mark.asyncio
async def test_csv_replay_yields_all_rows():
    src = CsvReplayQuoteSource(str(FIXTURE), delay=0.0)
    ticks = [t async for t in src.stream()]
    assert len(ticks) == 15  # fixture 15 数据行
    assert all(isinstance(t, QuoteTick) for t in ticks)
    assert ticks[0].code == "000060"
