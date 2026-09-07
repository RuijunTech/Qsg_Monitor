"""Mock 聚合层数据源：每 interval 秒生成 mock 信号/策略记录并灌入 bus。

M4 用它替代真实的"信号输出端点 / 策略输出端点"网络客户端（后续里程碑接入真实端点）。
"""

import asyncio
import random
import time

from .bus import RecordBus
from .records import SignalRecord, StrategyRecord

SYMBOLS = ["600000.SH", "000001.SZ", "300750.SZ", "002594.SZ"]
SIGNAL_IDS = ["pct_change", "turnover_norm"]


class MockAggregationSource:
    def __init__(self, bus: RecordBus, interval: float = 0.5):
        self.bus = bus
        self.interval = interval

    async def run(self) -> None:
        while True:
            symbol = random.choice(SYMBOLS)
            ts = int(time.time() * 1000)
            if random.random() < 0.7:
                record = SignalRecord(
                    signal_id=random.choice(SIGNAL_IDS),
                    symbol=symbol,
                    timestamp=ts,
                    score=round(random.uniform(0.05, 0.12), 4),
                )
            else:
                record = StrategyRecord(
                    strategy_id="first_board",
                    symbol=symbol,
                    timestamp=ts,
                    score=round(random.uniform(0.05, 0.12), 4),
                )
            self.bus.publish(record)
            await asyncio.sleep(self.interval)
