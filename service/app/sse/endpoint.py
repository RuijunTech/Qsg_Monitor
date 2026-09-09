"""SSE 单向推送端点（sse-starlette）。"""

from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, Request
from sse_starlette.sse import EventSourceResponse

from .. import state
from ..auth.deps import get_current_user
from ..auth.schemas import TokenPayload
from ..ingress.records import SignalRecord
from ..quote.models import QuoteAlert
from ..subscriptions.filter import match

if TYPE_CHECKING:
    from ..ingress.records import BusMessage

router = APIRouter(tags=["sse"])


def filter_to_event(record: "BusMessage", user_id: str) -> dict | None:
    """把一条记录按某用户的订阅过滤，命中则返回 SSE 事件 dict，否则 None。

    抽成纯函数以便单测（SSE 流式本身依赖 mock 源持续灌数据，in-process 测试会阻塞）。

    QuoteAlert 三条件命中：面向所有登录用户，不经订阅过滤，直接返回 quote_alert 事件。
    """
    if isinstance(record, QuoteAlert):
        return {"event": "quote_alert", "data": record.model_dump_json()}
    subs = state.store.list(user_id)
    if any(match(record, s) for s in subs):
        kind = "signal" if isinstance(record, SignalRecord) else "strategy"
        return {"event": kind, "data": record.model_dump_json()}
    return None


@router.get("/sse/stream")
async def stream(request: Request, user: TokenPayload = Depends(get_current_user)):
    async def gen():
        async for record in state.bus.subscribe():
            if await request.is_disconnected():
                break
            ev = filter_to_event(record, user.user_id)
            if ev is not None:
                yield ev

    return EventSourceResponse(gen())
