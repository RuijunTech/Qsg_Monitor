"""多模型打分状态接口（D27）：只读、不鉴权（沿看板/health 现状）。"""

from __future__ import annotations

from fastapi import APIRouter

from . import multi_lifecycle

router = APIRouter(prefix="/admin/multi-score", tags=["multi-score"])


def _db_path() -> str:
    """延迟取 main 的路径函数（避免循环导入）。"""
    import os

    return os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db")


@router.get("/status")
def get_multi_score_status() -> dict:
    return multi_lifecycle.multi_score_status(_db_path())
