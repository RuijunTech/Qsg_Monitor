"""Sector API 路由：题材指数、股票快查、SSE 实时推送。"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import AsyncIterator

from fastapi import APIRouter, HTTPException, Request
from sse_starlette.sse import EventSourceResponse

from . import state as sector_state

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/sector", tags=["sector"])


# ── REST ──────────────────────────────────────────────────────────────

@router.get("/topics")
def list_topics():
    """当日活跃题材列表（含平日指数值、涨跌幅、成分股数）。无需 tick，开盘前即可查询。"""
    eng = sector_state.sector_engine
    if eng is None:
        raise HTTPException(503, "SectorEngine 未初始化，请稍后再试")

    tw      = eng.topic_window
    indices = eng.all_indices()  # tick 驱动后才有数据，开盘前为空
    active  = tw.active_topics()

    result = []
    for ts in active:
        meta = tw.topics[ts]
        idx  = indices.get(ts, {})
        result.append({
            "ts_code":  ts,
            "name":     meta["name"],
            "value":    idx.get("value", 1.0),
            "pct_chg":  round(idx.get("pct_chg", 0.0), 2),
            "active_n": idx.get("active_n", 0),
            "member_n": len(meta["members"]),
            "active":   True,
        })
    # 按涨跌幅降序（开盘前均为 0，按题材内成员数排序）
    result.sort(key=lambda x: (x["pct_chg"], x["member_n"]), reverse=True)
    return {"topics": result, "total": len(result)}


@router.get("/topics/{ts_code}")
def get_topic(ts_code: str):
    """单个题材详情：指数 + 成分股排名。"""
    eng = sector_state.sector_engine
    if eng is None:
        raise HTTPException(503, "SectorEngine 未初始化")

    tw = eng.topic_window
    if ts_code not in tw.topics:
        raise HTTPException(404, f"题材 {ts_code} 不存在")

    meta    = tw.topics[ts_code]
    members = tw.get_members(ts_code)
    idx     = eng.all_indices().get(ts_code, {})

    # 当前排名（上次 flush 的结果）
    rankings_raw = eng._score_engine.score_sector(ts_code, members)

    stock_list = []
    for r in rankings_raw[:20]:  # 最多返回前20
        info = eng.get_stock(r["ts_code"])
        stock_list.append({
            "ts_code":    r["ts_code"],
            "rank":       r["rank"],
            "score":      r["score"],
            "name":       info.get("name", ""),
            "price":      info.get("price", 0.0),
            "pct_chg":    round(info.get("pct_chg_today", 0.0), 2),
            "seal_state": info.get("seal_state", ""),
            "seal_amount":info.get("seal_amount", 0.0),
            "lu_days":    info.get("lu_days", 0),
        })

    return {
        "ts_code": ts_code,
        "name":    meta["name"],
        "active":  meta["active"],
        "index":   {
            "value":    idx.get("value", 1.0),
            "pct_chg":  round(idx.get("pct_chg", 0.0), 2),
            "active_n": idx.get("active_n", 0),
        },
        "rankings": stock_list,
    }


@router.get("/stock/{ts_code}")
def get_stock(ts_code: str):
    """单只股票信息：历史 + 实时 + 所属题材。"""
    eng = sector_state.sector_engine
    if eng is None:
        raise HTTPException(503, "SectorEngine 未初始化")

    info   = eng.get_stock(ts_code)
    topics = eng.topic_window.get_topics_for_stock(ts_code)

    topic_list = []
    for t in topics[:5]:
        meta = eng.topic_window.topics.get(t, {})
        topic_list.append({
            "ts_code": t,
            "name":    meta.get("name", ""),
            "active":  meta.get("active", False),
        })

    return {**info, "topics": topic_list}


# ── SSE ───────────────────────────────────────────────────────────────

@router.get("/stream")
async def sector_stream(request: Request):
    """实时推送：每秒发送题材指数快照 + 排名变化。"""
    async def gen() -> AsyncIterator[dict]:
        while True:
            if await request.is_disconnected():
                break
            await asyncio.sleep(1.0)

            eng = sector_state.sector_engine
            if eng is None:
                continue

            # flush：重算脏题材，获取本轮更新
            result = eng.flush()
            indices  = result.get("indices", {})
            rankings = result.get("rankings", {})

            if not indices:
                continue

            payload = {
                "type":     "sector_update",
                "indices":  [
                    {
                        "ts_code":  ts,
                        "name":     idx.get("name", ""),
                        "pct_chg":  round(idx.get("pct_chg", 0.0), 2),
                        "active_n": idx.get("active_n", 0),
                    }
                    for ts, idx in sorted(
                        indices.items(),
                        key=lambda x: x[1].get("pct_chg", 0), reverse=True
                    )[:20]  # 最多推前20个题材
                ],
                "top_leaders": [
                    {
                        "topic":   ts,
                        "leader":  r[0]["ts_code"] if r else "",
                        "score":   r[0]["score"] if r else 0.0,
                    }
                    for ts, r in rankings.items() if r
                ][:10],
            }
            yield {"event": "sector_update", "data": json.dumps(payload, ensure_ascii=False)}

    return EventSourceResponse(gen())
