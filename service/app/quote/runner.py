"""行情运行器：把 QuoteSource 的 tick 喂给识别引擎，命中 alert 灌入 bus。"""

import logging

from ..ingress.bus import RecordBus
from .conditions import QuoteConditionEngine
from .source import QuoteSource

logger = logging.getLogger(__name__)


class QuoteRunner:
    """持续消费 QuoteSource tick，驱动 QuoteConditionEngine，并将命中的 QuoteAlert 发布到 RecordBus。"""

    def __init__(self, source: QuoteSource, engine: QuoteConditionEngine, bus: RecordBus) -> None:
        self._source = source
        self._engine = engine
        self._bus = bus

    async def run(self) -> None:
        """异步拉取 tick 流，评估三条件，命中则发布 alert。正常遍历完 source 后返回。

        单个 tick 处理失败不会终止整个 runner——异常被捕获并记录，后续 tick 继续处理。
        """
        async for tick in self._source.stream():
            try:
                for alert in self._engine.evaluate(tick):
                    self._bus.publish(alert)
            except Exception:  # noqa: BLE001
                logger.exception(
                    "quote runner: failed to process tick %r", getattr(tick, "code", "?")
                )
