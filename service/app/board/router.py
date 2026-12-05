from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request
from sse_starlette.sse import EventSourceResponse

from . import sources
from .broadcast import broadcaster, build_panels
from .position_advice import get_position_advice

router = APIRouter(prefix="/board", tags=["board"])


@router.get("/dates")
def board_dates(limit: int = Query(30, ge=1, le=250)) -> dict:
    """可切换的交易日：库里实际有看板数据的最近 N 个（降序，带行数）。

    纯读；供前端「交易日」下拉。与 ``/quote/mode.available_dates``（MDBX 目录）不同——
    这里只列能在看板展示的日期。``today`` 用于把“今天”标成实时项。
    """
    return {"today": sources.today(), "dates": sources.board_dates(limit)}


@router.get("/panels")
def board_panels(date: str) -> dict:
    """按交易日读库返回一帧看板（一次性，**不是回放**）。

    - 不切换后端模式、不重放 tick、不写库；历史视图**跳过封板概率门槛 / latch /
      竞价冻结**（表里有多少行就展示多少行，口径 B）；
    - 当月（今天）与该端点外的实时口径一致：仍按门槛过滤；
    - 响应结构与 SSE 帧一致（``{date, groups, columns, model_score_close?}``），
      前端零适配。
    """
    if not (len(date) == 8 and date.isdigit()):
        raise HTTPException(status_code=400, detail="date 需为 YYYYMMDD")
    return build_panels(date, show_all=date != sources.today())


@router.get("/position-advice")
def board_position_advice(trade_date: str) -> dict:
    """看板头部「仓位」：外部 market-timing 的择时方案仓位（4 内置 + 最新用户方案 + 下拉）。

    失败时 200 + 空列表 + ``error``（前端隐藏整块），不阻断看板。**不鉴权**同 SSE。
    前端旧参数 ``limit`` 已不再使用（FastAPI 会忽略未知 query 参数）。
    """
    return get_position_advice(trade_date)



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
