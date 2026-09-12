"""行情模式控制路由：查询/切换实时与回放模式（issue #31）。

  GET  /quote/mode        当前模式 + 可回放日期列表
  POST /quote/mode        运行时切换模式
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import state as app_state
from ..market import state as market_state
from .control import list_replay_dates

router = APIRouter(prefix="/quote", tags=["quote"])


class ModeSwitchRequest(BaseModel):
    mode: str = Field(..., description="live | replay")
    date: str = Field("", description="回放交易日 YYYYMMDD（replay 必填）")
    speed: float = Field(0.0, ge=0, description="加速倍率：0=全速，2=2倍速按 tick.time 还原")


def _state_dict() -> dict:
    ctrl = app_state.quote_control
    if ctrl is None:
        return {"mode": "unknown", "running": False, "date": "", "speed": 0.0,
                "csv_path": "", "latest_tick_time": ""}
    s = ctrl.state
    return {
        "mode": s.mode, "date": s.date, "speed": s.speed,
        "csv_path": s.csv_path, "running": s.running,
        # 最新 tick 交易所时间（回放时即“回放当前时间”，区别于浏览器本地时间）
        "latest_tick_time": market_state.tick_cache.latest_tick_time,
    }


@router.get("/mode")
def get_mode() -> dict:
    """当前运行模式 + 可回放日期（供前端下拉）。"""
    return {**_state_dict(), "available_dates": list_replay_dates()}


@router.post("/mode")
async def switch_mode(req: ModeSwitchRequest) -> dict:
    """运行时切换 live/replay，无需重启进程。"""
    ctrl = app_state.quote_control
    if ctrl is None:
        raise HTTPException(status_code=503, detail="quote control 未就绪")
    try:
        await ctrl.switch(req.mode, date=req.date, speed=req.speed)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {**_state_dict(), "available_dates": list_replay_dates()}
