from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from ..auth.deps import get_current_user
from .panels import build_panels

router = APIRouter(prefix="/board", tags=["board"])


@router.get("/panels")
def panels(date: str | None = Query(default=None, pattern=r"^\d{8}$"), _user=Depends(get_current_user)) -> dict:
    return build_panels(date)
