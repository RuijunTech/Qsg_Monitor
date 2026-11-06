from __future__ import annotations

from fastapi import APIRouter, Request
from sse_starlette.sse import EventSourceResponse

from .broadcast import broadcaster
from .position_advice import get_position_advice

router = APIRouter(prefix="/board", tags=["board"])


@router.get("/position-advice")
def board_position_advice(trade_date: str, limit: int = 20) -> dict:
    """看板头部「仓位」：外部 market-timing 的 items[].base_position 均值（百分比，2 位小数）。

    失败时 200 + ``position_pct=None``（前端隐藏徽标），不阻断看板。**不鉴权**同 SSE。
    """
    return get_position_advice(trade_date, limit)



@router.get("/first-board-auction/stream")
async def first_board_auction_stream(request: Request):
    """看板 SSE 推送（替代已删除的 ``GET /board/first-board-auction`` 2s 轮询）。

    事件名 ``panels``，data 为全量看板 JSON；广播节奏见 ``broadcast.py``
    （默认 0.5s 一拍、内容不变不发帧、无订阅者不构建）。

    **不鉴权**（沿袭旧轮询端点的决策）：看板页面长时间挂着，token 过期后
    EventSource 持续 401 会把页面打挂，故只读推送开放。
    """

    async def gen():
        queue = broadcaster.subscribe()
        try:
            while True:
                if await request.is_disconnected():
                    break
                frame = await queue.get()
                yield {"event": "panels", "data": frame}
        finally:
            broadcaster.unsubscribe(queue)

    return EventSourceResponse(gen())
