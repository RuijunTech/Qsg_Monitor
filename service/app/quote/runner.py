"""行情运行器：把 QuoteSource 的 tick 喂给识别引擎，命中 alert 灌入 bus。"""

from ..ingress.bus import RecordBus
from .conditions import QuoteConditionEngine
from .source import QuoteSource


class QuoteRunner:
    """持续消费 QuoteSource tick，驱动 QuoteConditionEngine，并将命中的 QuoteAlert 发布到 RecordBus。"""

    def __init__(self, source: QuoteSource, engine: QuoteConditionEngine, bus: RecordBus) -> None:
        self._source = source
        self._engine = engine
        self._bus = bus

    async def run(self) -> None:
        """异步拉取 tick 流，评估三条件，命中则发布 alert。正常遍历完 source 后返回。"""
        async for tick in self._source.stream():
            for alert in self._engine.evaluate(tick):
                self._bus.publish(alert)
