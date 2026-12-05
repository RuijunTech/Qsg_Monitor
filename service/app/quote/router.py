"""行情模式控制路由：查询/切换实时与回放模式（issue #31）。

  GET  /quote/mode        当前模式 + 可回放日期列表
  POST /quote/mode        运行时切换模式
"""

from __future__ import annotations

import asyncio
import logging
import os

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .. import state as app_state
from ..market import state as market_state
from ..persistence.snapshot_reader import MarketSnapshotReader
from .control import list_replay_dates

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/quote", tags=["quote"])

# 全市场快照共享内存段（多实例靠 MARKET_SNAPSHOT_SEGMENT 隔离，与 board/sources.py 一致）
SNAPSHOT_SEGMENT = os.getenv("MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_aggregation_snapshot")


class ModeSwitchRequest(BaseModel):
    mode: str = Field(..., description="live | replay")
    date: str = Field("", description="回放交易日 YYYYMMDD（replay 必填）")
    speed: float = Field(0.0, ge=0, description="加速倍率：0=全速，2=2倍速按 tick.time 还原")


class SeekRequest(BaseModel):
    time: str = Field(..., description="目标时刻 HH:MM 或 HH:MM:SS（极速快进到此时刻后暂停）")


def _state_dict() -> dict:
    ctrl = app_state.quote_control
    sig = app_state.signal_ingest
    # mode/date 优先取 SignalIngestManager（因子宿主子进程：tick/tick 时间）
    mode = sig.mode if sig is not None else (ctrl.state.mode if ctrl is not None else "unknown")
    date = sig.date if sig is not None else (ctrl.state.date if ctrl is not None else "")
    # speed/paused 优先取 sig（信号链路，前端回放时间从快照读 = sig 进度）
    speed = sig.speed if sig is not None else 0.0
    # paused 取「信号链 SIGSTOP」与「回放源自动暂停（seek 到点）」的并集：
    # 合并后 tick 与因子同进程，只取 sig 会漏掉 seek 的自动暂停。
    paused = sig.paused if sig is not None else False
    if ctrl is not None and ctrl.state.paused:
        paused = True
    csv_path = ""
    running = False
    seeking = False
    if ctrl is not None:
        s = ctrl.state
        if sig is None:
            speed = s.speed
            paused = s.paused
        csv_path = s.csv_path
        running = s.running
        seeking = s.seeking
    return {
        "mode": mode, "date": date, "speed": speed,
        "csv_path": csv_path, "running": running,
        "paused": paused, "seeking": seeking,
        # 非空 = 因子链路降级（宿主二进制/信号 .so 缺失），因子与打分不可用
        "signal_ingest_degraded": sig.degraded if sig is not None else "",
        # 市场时间（从 MarketSnapshotStore 快照读最新 tick 交易所时间）
        "latest_tick_time": _market_time(),
    }


def _market_time() -> str:
    """从 MarketSnapshotStore（共享内存）读最新市场时间。"""
    reader = MarketSnapshotReader(SNAPSHOT_SEGMENT)
    if not reader.open():
        return market_state.tick_cache.latest_tick_time
    try:
        return reader.market_time()
    finally:
        reader.close()


@router.get("/mode")
def get_mode() -> dict:
    """当前运行模式 + 可回放日期（供前端下拉）。"""
    return {**_state_dict(), "available_dates": list_replay_dates()}


@router.post("/mode")
async def switch_mode(req: ModeSwitchRequest) -> dict:
    """运行时切换 live/replay，无需重启进程。

    两条链路：
    1. SignalIngestManager（因子宿主子进程：MDBX → 因子 .so）——同步切换
    2. QuoteControl（旧 tick 消费：题材/报警/价格）——后台切换（避免
       MdbxReplaySource 全速回放阻塞事件循环，见 issue #53）
    """
    ctrl = app_state.quote_control
    if ctrl is None:
        raise HTTPException(status_code=503, detail="quote control 未就绪")

    # 后台切换 QuoteControl（不阻塞 switch_mode 返回）
    asyncio.create_task(_ctrl_switch(ctrl, req))

    # 同步切换 SignalIngestManager（因子宿主子进程）
    sig_ingest = app_state.signal_ingest
    if sig_ingest is not None:
        try:
            await sig_ingest.start(
                req.mode,
                date=req.date,
                speed=req.speed if req.mode == "replay" else 0.0,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("signal ingest 切换失败 mode=%s: %s", req.mode, exc)
    return {**_state_dict(), "available_dates": list_replay_dates()}


async def _ctrl_switch(ctrl, req: ModeSwitchRequest) -> None:
    """后台切换 QuoteControl（隔离异常与阻塞）。"""
    try:
        await ctrl.switch(req.mode, date=req.date, speed=req.speed)
    except (ValueError, FileNotFoundError) as exc:
        logger.warning("quote control 切换失败 mode=%s: %s", req.mode, exc)
    except Exception as exc:  # noqa: BLE001
        logger.warning("quote control 切换异常 mode=%s: %s", req.mode, exc)


@router.post("/pause")
async def pause() -> dict:
    """暂停回放（仅 replay 模式有效）。"""
    ctrl = app_state.quote_control
    if ctrl is None:
        raise HTTPException(status_code=503, detail="quote control 未就绪")
    # 同步暂停信号链路（因子宿主：SIGSTOP）
    sig_ingest = app_state.signal_ingest
    if sig_ingest is not None:
        sig_ingest.pause()
    await ctrl.pause()
    return {**_state_dict(), "available_dates": list_replay_dates()}


@router.post("/resume")
async def resume() -> dict:
    """继续回放。"""
    ctrl = app_state.quote_control
    if ctrl is None:
        raise HTTPException(status_code=503, detail="quote control 未就绪")
    # 同步继续信号链路（因子宿主：SIGCONT）
    sig_ingest = app_state.signal_ingest
    if sig_ingest is not None:
        sig_ingest.resume()
    await ctrl.resume()
    return {**_state_dict(), "available_dates": list_replay_dates()}


@router.post("/seek")
async def seek(req: SeekRequest) -> dict:
    """极速快进到指定时刻后自动暂停（仅 replay）。"""
    ctrl = app_state.quote_control
    if ctrl is None:
        raise HTTPException(status_code=503, detail="quote control 未就绪")
    try:
        await ctrl.seek(req.time)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {**_state_dict(), "available_dates": list_replay_dates()}
