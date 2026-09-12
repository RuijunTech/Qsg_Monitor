"""市场数据 REST 接口：三个实时列表。"""
from __future__ import annotations

import sqlite3
from pathlib import Path
from collections import defaultdict

from fastapi import APIRouter

from . import state as mkt
from ..sector import state as sector_state

router = APIRouter(prefix="/market", tags=["market"])

EVENTS_DB = Path("/nas/event-stocks-cj/events.db")


def _get_stock_topics(ts_code: str) -> list[str]:
    """从 SectorEngine topic_window 取股票所属题材名列表（最多3个，按热度排序）。"""
    eng = sector_state.sector_engine
    if eng is None:
        return []
    topics = eng.topic_window.get_topics_for_stock(ts_code)
    # topics 是 ts_code 列表，取名称
    result = []
    for ts in topics[:5]:
        meta = eng.topic_window.topics.get(ts, {})
        if meta.get("active") and meta.get("name"):
            # 取该题材内该股票的 hot_num 用于排序
            hot = meta.get("member_meta", {}).get(ts_code, {}).get("hot_num", 0)
            result.append((hot, meta["name"]))
    result.sort(reverse=True)
    return [name for _, name in result[:3]]


def _get_stock_news(ts_code: str) -> str:
    """从 events.db 取最近一条关联新闻标题（最近30天，按相关性优先）。"""
    if not EVENTS_DB.exists():
        return ""
    try:
        con = sqlite3.connect(EVENTS_DB)
        row = con.execute("""
            SELECT topic_name, calendar_day, star_score, if_chance
            FROM event_stocks
            WHERE code = ? AND main_id = primary_main_id
            ORDER BY calendar_day DESC, if_chance DESC, star_score DESC
            LIMIT 1
        """, (ts_code,)).fetchone()
        con.close()
        if row:
            days_ago = _days_ago(row[1])
            tag = f"({days_ago}天前)" if days_ago > 3 else ""
            return f"{row[0][:24]}{tag}"
        return ""
    except Exception:  # noqa: BLE001
        return ""


def _days_ago(iso_date: str) -> int:
    try:
        from datetime import date
        today = date.today()
        d = date(int(iso_date[:4]), int(iso_date[5:7]), int(iso_date[8:]))
        return (today - d).days
    except Exception:
        return 999


def _get_name(ts_code: str) -> str:
    """从全量名称字典取中文名，找不到返回空。"""
    return mkt.stock_names.get(ts_code, "") or mkt.prev_limit_up.get(ts_code, {}).get("name", "")


def _get_topics_and_news(ts_code: str) -> tuple[list[str], str]:
    """
    从 events.db 查询股票对应的题材和最新新闻。
    题材：取最近N条中不重复的 layer（产业链层级）
    新闻：最近一条高相关度的 topic_name
    """
    if not EVENTS_DB.exists():
        return [], ""
    try:
        con = sqlite3.connect(EVENTS_DB)
        rows = con.execute("""
            SELECT topic_name, calendar_day, star_score, if_chance, layer
            FROM event_stocks
            WHERE code = ? AND main_id = primary_main_id
            ORDER BY calendar_day DESC, if_chance DESC, star_score DESC
            LIMIT 5
        """, (ts_code,)).fetchall()
        con.close()
        if not rows:
            return [], ""
        # 题材：取层级去重，最多3个
        seen: set[str] = set()
        topics: list[str] = []
        for r in rows:
            layer = (r[4] or "").strip()
            if layer and layer not in seen:
                seen.add(layer)
                topics.append(layer)
                if len(topics) >= 3:
                    break
        # 新闻：取相关性最高的一条
        best = rows[0]
        days = _days_ago(best[1])
        tag  = f"({days}天前)" if days > 3 else ""
        news = f"{best[0][:28]}{tag}"
        return topics, news
    except Exception:  # noqa: BLE001
        return [], ""


# 兼容旧接口，只取新闻部分
_get_stock_topics = lambda ts: _get_topics_and_news(ts)[0]  # noqa: E731
_get_stock_news   = lambda ts: _get_topics_and_news(ts)[1]  # noqa: E731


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


@router.get("/yesterday-first-board")
def yesterday_first_board():
    """
    昨日首板（limit_times=1）的股票，今日实时表现。
    按今日涨幅降序，不与连板标的重叠。
    """
    cache  = mkt.tick_cache.get_all()
    result = []
    for ts, meta in mkt.prev_limit_up.items():
        if (meta.get("limit_times") or 1) != 1:
            continue   # 只要首板
        snap  = cache.get(ts)
        result.append({
            "ts_code":     ts,
            "name":        _get_name(ts),
            "limit_times": 1,
            "prev_close":  meta.get("close") or 0.0,
            "price":       snap.price       if snap else 0.0,
            "pct_chg":     snap.pct_chg     if snap else 0.0,
            "open":        snap.open        if snap else 0.0,
            "high":        snap.high        if snap else 0.0,
            "upper_limit": snap.upper_limit if snap else 0.0,
            "bid_v1":      snap.bid_v1      if snap else 0,
            "seal_amount": round(snap.seal_amount / 1e4, 1) if snap else 0.0,
            "is_touched":  snap.is_touched  if snap else False,
            "is_sealed":   snap.is_sealed   if snap else False,
            "is_one_word": snap.is_one_word if snap else False,
            "seal_state":  snap.seal_state  if snap else "",
            "has_tick":    snap is not None,
        })
    result.sort(key=lambda x: x["pct_chg"], reverse=True)
    return {"stocks": result, "total": len(result)}


@router.get("/yesterday-consecutive")
def yesterday_consecutive():
    """
    昨日连板（limit_times≥2）的股票，今日实时表现。
    按昨日板数降序，同板数按今日涨幅降序。不与首板重叠。
    """
    cache  = mkt.tick_cache.get_all()
    result = []
    for ts, meta in mkt.prev_limit_up.items():
        lt = meta.get("limit_times") or 1
        if lt < 2:
            continue   # 只要连板
        snap  = cache.get(ts)
        result.append({
            "ts_code":     ts,
            "name":        _get_name(ts),
            "limit_times": lt,
            "prev_close":  meta.get("close") or 0.0,
            "price":       snap.price       if snap else 0.0,
            "pct_chg":     snap.pct_chg     if snap else 0.0,
            "open":        snap.open        if snap else 0.0,
            "high":        snap.high        if snap else 0.0,
            "upper_limit": snap.upper_limit if snap else 0.0,
            "bid_v1":      snap.bid_v1      if snap else 0,
            "seal_amount": round(snap.seal_amount / 1e4, 1) if snap else 0.0,
            "is_touched":  snap.is_touched  if snap else False,
            "is_sealed":   snap.is_sealed   if snap else False,
            "is_one_word": snap.is_one_word if snap else False,
            "seal_state":  snap.seal_state  if snap else "",
            "has_tick":    snap is not None,
        })
    result.sort(key=lambda x: (-(x["limit_times"]), -x["pct_chg"]))
    return {"stocks": result, "total": len(result)}


@router.get("/yesterday-limit")
def yesterday_limit():
    """
    昨日所有涨停股票今日表现（兼容接口，包含首板+连板）。
    不建议直接使用，优先用 yesterday-first-board / yesterday-consecutive。
    """
    first  = yesterday_first_board()["stocks"]
    consec = yesterday_consecutive()["stocks"]
    result = first + consec
    result.sort(key=lambda x: x["pct_chg"], reverse=True)
    return {"stocks": result, "total": len(result)}


@router.get("/touched-today")
def touched_today():
    """
    今日触板股（9:30 后 high >= upper_limit），按当前涨幅降序。
    """
    cache  = mkt.tick_cache.get_all()
    result = []
    for ts, snap in cache.items():
        if not snap.is_touched:
            continue
        result.append({
            **_snap_to_dict(snap),
            "name":        _get_name(ts),
            "limit_times": mkt.prev_limit_up.get(ts, {}).get("limit_times") or 0,
        })
    result.sort(key=lambda x: x["pct_chg"], reverse=True)
    return {"stocks": result, "total": len(result)}


@router.get("/one-word-board")
def one_word_board():
    """
    今日一字板股票（open >= upper_limit）。
    按封单金额降序，含题材和最新新闻事件。
    """
    cache  = mkt.tick_cache.get_all()
    result = []
    for ts, snap in cache.items():
        if not snap.is_one_word:
            continue
        topics, news = _get_topics_and_news(ts)
        result.append({
            **_snap_to_dict(snap),
            "name":        _get_name(ts),
            "limit_times": mkt.prev_limit_up.get(ts, {}).get("limit_times") or 0,
            "topics":      topics,
            "news":        news,
        })
    result.sort(key=lambda x: x["seal_amount"], reverse=True)
    return {"stocks": result, "total": len(result)}


@router.get("/consecutive-board")
def consecutive_board():
    """
    今日连板成功的股票（昨日涨停 + 今日触板）。
    按连板天数降序（多板的排前面），同板数按涨幅降序。
    展示连板状态如「1进2」「2进3」等。
    """
    cache       = mkt.tick_cache.get_all()
    touched_set = {ts for ts, snap in cache.items() if snap.is_touched}

    result = []
    for ts, meta in mkt.prev_limit_up.items():
        if ts not in touched_set:
            continue                       # 昨日涨停但今日未触板，连板失败
        snap       = cache.get(ts)
        prev_times = meta.get("limit_times") or 1
        today_n    = prev_times + 1       # 今日目标板数
        stage      = f"{prev_times}进{today_n}"
        topics, news = _get_topics_and_news(ts)
        result.append({
            "ts_code":      ts,
            "name":         _get_name(ts),
            "prev_times":   prev_times,   # 昨日板数
            "today_n":      today_n,       # 今日目标板数
            "stage":        stage,         # 展示字符串
            "prev_close":   meta.get("close") or 0.0,
            "price":        snap.price        if snap else 0.0,
            "pct_chg":      snap.pct_chg      if snap else 0.0,
            "upper_limit":  snap.upper_limit  if snap else 0.0,
            "open":         snap.open         if snap else 0.0,
            "high":         snap.high         if snap else 0.0,
            "bid_v1":       snap.bid_v1       if snap else 0,
            "seal_amount":  round(snap.seal_amount / 1e4, 1) if snap else 0.0,
            "is_sealed":    snap.is_sealed    if snap else False,
            "is_one_word":  snap.is_one_word  if snap else False,
            "seal_state":   snap.seal_state   if snap else "",
            "topics":       topics,
            "news":         news,
        })

    # 按昨日板数降序，同板数按涨幅降序
    result.sort(key=lambda x: (x["prev_times"], x["pct_chg"]), reverse=True)
    return {"stocks": result, "total": len(result)}


@router.get("/snapshot/{ts_code}")
def get_snapshot(ts_code: str):
    """单只股票当前快照。"""
    snap = mkt.tick_cache.get(ts_code)
    if snap is None:
        return {"ts_code": ts_code, "has_tick": False}
    return {**_snap_to_dict(snap), "has_tick": True}


@router.get("/auction-limit-up")
def get_auction_limit_up() -> dict:
    """集合竞价涨停列表（09:15-09:25 有效）。
    
    返回当前竞价涨停股票，09:25 后清空。
    """
    from .auction import get_auction_limit_list
    stocks = get_auction_limit_list()
    return {"stocks": stocks, "total": len(stocks)}
