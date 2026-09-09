"""进程内 pub/sub：ingress 灌入记录，SSE 端点按订阅拉取。

M4 单进程 uvicorn 下可用；M5+ 多进程/多实例时需替换为 Redis pub/sub 或 NATS（见 state.py）。

注：bus 现同时承载 quote.models.QuoteAlert（三条件命中），SSE 端点用 isinstance 区分。
"""

import asyncio
from typing import TYPE_CHECKING, AsyncIterator, Set

from .records import Record

if TYPE_CHECKING:
    from .records import BusMessage


class RecordBus:
    def __init__(self, maxsize: int = 1000):
        self._maxsize = maxsize
        self._subscribers: Set[asyncio.Queue] = set()

    def publish(self, record: "BusMessage") -> None:
        for q in list(self._subscribers):
            if q.full():
                # 背压策略（骨架）：满时丢最旧。TODO(M5)：换 last-event-id 回放。
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(record)

    async def subscribe(self) -> AsyncIterator[Record]:
        q: asyncio.Queue = asyncio.Queue(maxsize=self._maxsize)
        self._subscribers.add(q)
        try:
            while True:
                yield await q.get()
        finally:
            self._subscribers.discard(q)
