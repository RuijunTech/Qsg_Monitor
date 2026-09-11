"""市场数据 REST 接口：三个实时列表。"""
from __future__ import annotations

from fastapi import APIRouter

from . import state as mkt

router = APIRouter(prefix="/market", tags=["market"])


def _snap_to_dict(snap) -> dict:
    """StockSnapshot → 前端所需字段。"""
    return {
        "ts_code":     snap.ts_code,
        "code":        snap.code,
        "time":        snap.time,
        "price":       snap.price,
        "pct_chg":     snap.pct_chg,
        "open":        snap.open,
        "high":        snap.high,
        "upper_limit": snap.upper_limit,
        "bid_p1":      snap.bid_p1,
        "bid_v1":      snap.bid_v1,
        "ask_p1":      snap.ask_p1,
        "ask_v1":      snap.ask_v1,
        "seal_amount": round(snap.seal_amount / 1e4, 1),  # 万元
        "is_touched":  snap.is_touched,
        "is_sealed":   snap.is_sealed,
        "is_one_word": snap.is_one_word,
        "seal_state":  snap.seal_state,
        "tick_count":  snap.tick_count,
    }


@router.get("/yesterday-limit")
def yesterday_limit():
    """
    昨日收盘涨停的股票，今日实时表现。
    按今日涨幅降序排列。
    无 tick 时 price/pct_chg 为 0（开盘前或非交易时段）。
    """
    cache  = mkt.tick_cache.get_all()
    result = []

    for ts, meta in mkt.prev_limit_up.items():
        snap  = cache.get(ts)
        entry = {
            "ts_code":      ts,
            "name":         meta.get("name", ""),
            "limit_times":  meta.get("limit_times") or 1,   # 昨日连板天数
            "prev_close":   meta.get("close") or 0.0,       # 昨日收盘价（=昨日涨停价）
            # 今日实时
            "price":        snap.price       if snap else 0.0,
            "pct_chg":      snap.pct_chg     if snap else 0.0,
            "open":         snap.open        if snap else 0.0,
            "high":         snap.high        if snap else 0.0,
            "upper_limit":  snap.upper_limit if snap else 0.0,
            "bid_v1":       snap.bid_v1      if snap else 0,
            "seal_amount":  round(snap.seal_amount / 1e4, 1) if snap else 0.0,
            "is_touched":   snap.is_touched  if snap else False,
            "is_sealed":    snap.is_sealed   if snap else False,
            "is_one_word":  snap.is_one_word if snap else False,
            "seal_state":   snap.seal_state  if snap else "",
            "has_tick":     snap is not None,
        }
        result.append(entry)

    result.sort(key=lambda x: x["pct_chg"], reverse=True)
    return {"stocks": result, "total": len(result)}


@router.get("/touched-today")
def touched_today():
    """
    今日触板股（9:30 后 high >= upper_limit），按当前涨幅降序。
    包含封板 / 炸板 / 一字板等所有触板状态。
    """
    cache  = mkt.tick_cache.get_all()
    name_map = {ts: v.get("name", "") for ts, v in mkt.prev_limit_up.items()}

    result = []
    for ts, snap in cache.items():
        if not snap.is_touched:
            continue
        result.append({
            **_snap_to_dict(snap),
            "name":       name_map.get(ts, ""),
            # 昨日连板天数（今日触板股若昨日也涨停则会有）
            "limit_times": mkt.prev_limit_up.get(ts, {}).get("limit_times") or 0,
        })

    result.sort(key=lambda x: x["pct_chg"], reverse=True)
    return {"stocks": result, "total": len(result)}


@router.get("/one-word-board")
def one_word_board():
    """
    今日一字板股票（open >= upper_limit）。
    按封单金额降序（封板最稳的排前面）。
    """
    cache    = mkt.tick_cache.get_all()
    name_map = {ts: v.get("name", "") for ts, v in mkt.prev_limit_up.items()}

    result = []
    for ts, snap in cache.items():
        if not snap.is_one_word:
            continue
        result.append({
            **_snap_to_dict(snap),
            "name":        name_map.get(ts, ""),
            "limit_times": mkt.prev_limit_up.get(ts, {}).get("limit_times") or 0,
        })

    result.sort(key=lambda x: x["seal_amount"], reverse=True)
    return {"stocks": result, "total": len(result)}


@router.get("/snapshot/{ts_code}")
def get_snapshot(ts_code: str):
    """单只股票当前快照。"""
    snap = mkt.tick_cache.get(ts_code)
    if snap is None:
        return {"ts_code": ts_code, "has_tick": False}
    return {**_snap_to_dict(snap), "has_tick": True}
