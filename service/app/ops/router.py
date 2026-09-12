"""运维操作端点：手动触发检查清单、查询状态。"""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from .checklist import run_open_checklist, run_close_checklist, STATUS_DIR

router = APIRouter(prefix="/ops", tags=["ops"])


class ChecklistRequest(BaseModel):
    date: str = Field(..., description="交易日 YYYYMMDD")
    stage: str = Field(..., description="open | close")


@router.post("/checklist")
async def trigger_checklist(req: ChecklistRequest):
    """手动触发开盘/收盘检查清单（通常由启动/cron 自动触发）。"""
    if req.stage == "open":
        result = run_open_checklist(req.date)
    elif req.stage == "close":
        result = run_close_checklist(req.date)
    else:
        raise HTTPException(status_code=400, detail="stage 必须为 open 或 close")
    return result


@router.get("/checklist")
async def get_checklist(date: str, stage: str):
    """查询指定日期的检查清单状态（读 JSON 文件）。"""
    if stage not in ("open", "close"):
        raise HTTPException(status_code=400, detail="stage 必须为 open 或 close")
    path = STATUS_DIR / f"{date}.{stage}.json"
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"未找到 {date} {stage} 检查清单")
    import json
    return json.loads(path.read_text(encoding="utf-8"))
