"""数据源 REST 路由（JWT 保护）。"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..auth.deps import get_current_user
from ..auth.schemas import TokenPayload
from . import tushare

router = APIRouter(prefix="/datasources", tags=["datasources"])


class TushareQueryRequest(BaseModel):
    api: str
    params: dict = {}


@router.get("/tushare/apis")
def tushare_apis(_: TokenPayload = Depends(get_current_user)):
    try:
        return {"apis": tushare.list_apis()}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"tushare 数据源不可用: {type(e).__name__}")


@router.post("/tushare/query")
def tushare_query(req: TushareQueryRequest, _: TokenPayload = Depends(get_current_user)):
    try:
        return {"data": tushare.query(req.api, req.params)}
    except KeyError:
        raise HTTPException(status_code=404, detail=f"unknown api: {req.api}")
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"query failed: {type(e).__name__}")
