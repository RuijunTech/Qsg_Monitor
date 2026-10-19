"""市场数据 REST 接口：三个实时列表。"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from collections import defaultdict
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from . import state as mkt
from ..sector import state as sector_state
from ..persistence.snapshot_reader import MarketSnapshotReader
from ..topics import normalize_topic

router = APIRouter(prefix="/market", tags=["market"])

EVENTS_DB = Path("/nas/event-stocks-cj/events.db")
IMMUTABLE_DB = Path("/nas/qsg_monitor/state/immutable.db")
SNAPSHOT_SEGMENT = os.getenv("MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_aggregation_snapshot")


def _load_stock_status(trade_date: str) -> dict[str, dict]:
    """从 stock_status 表加载最新封板/价格状态（前端展示用，统一走 SQLite）。

    返回 {ts_code: {price, pct_chg, upper_limit, ...}}。
    """
    if not IMMUTABLE_DB.exists():
        return {}
    conn = sqlite3.connect(IMMUTABLE_DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM stock_status WHERE trade_date = ?", (trade_date,)
        ).fetchall()
        return {r["ts_code"]: dict(r) for r in rows}
    except sqlite3.OperationalError:
        return {}
    finally:
        conn.close()


def _load_snapshot() -> dict[str, dict]:
    """从 MarketSnapshotStore（共享内存）读全市场快照（每只股票最新状态）。"""
    reader = MarketSnapshotReader(SNAPSHOT_SEGMENT)
    if not reader.open():
        return {}
    try:
        return reader.read_snapshots()
    finally:
        reader.close()


def _today() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")


def _now_day_ns() -> int:
    """当前「当日纳秒」（0 点起算，与快照 last_tick_ns 同基准）。"""
    now = datetime.now(ZoneInfo("Asia/Shanghai"))
    return (now.hour * 3600 + now.minute * 60 + now.second) * 1_000_000_000 + now.microsecond * 1000


@router.get("/monitor")
def monitor() -> dict:
    """行情监控：市场时间 / 累计 tick / 连接状态（快照元数据）。"""
    reader = MarketSnapshotReader(SNAPSHOT_SEGMENT)
    if not reader.open():
        return {"connected": False, "market_time": "", "tick_count": 0, "last_tick_time": ""}
    try:
        last_tick = reader.last_tick_ns()
        market_time = reader.market_time()
        tick_count = reader.tick_count()
        # 连接判断：最近 tick 的 data_time 与当前时间差 < 30 秒（实时模式）
        # 回放模式下 last_tick 是历史时间，连接状态由子进程 running 兜底
        gap = _now_day_ns() - last_tick if last_tick > 0 else 1 << 62
        connected = 0 <= gap < 30_000_000_000
        return {
            "connected": connected,
            "market_time": market_time,
            "tick_count": tick_count,
            "last_tick_time": _ns_to_hms_str(last_tick),
        }
    finally:
        reader.close()


def _ns_to_hms_str(ns: int) -> str:
    if ns <= 0:
        return ""
    secs = ns // 1_000_000_000
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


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


def _get_manual_topics(ts_code: str) -> list[str]:
    """手工补录概念（覆盖 events.db.layer）；读不到时按无补录处理。"""
    try:
        from ..board.sources import load_manual_topics

        return load_manual_topics().get(ts_code, [])
    except Exception:  # noqa: BLE001
        return []


def _get_fallback_topics(ts_code: str, reason: str = "") -> list[str]:
    """同花顺概念兜底（KPL / 手工 / events 都没有时）。"""
    try:
        from ..board.concepts import load_fallback_topics
        from ..board.sources import rank_topics_by_reason

        topics = load_fallback_topics([ts_code]).get(ts_code, [])
        return rank_topics_by_reason(topics, reason)[:3]
    except Exception:  # noqa: BLE001
        return []


def _resolve_topics(
    ts_code: str, manual: list[str], topics: list[str], reason: str = ""
) -> list[str]:
    """概念优先级：手工补录 → events layer → 同花顺兜底。"""
    if manual:
        return manual
    if topics:
        return topics
    return _get_fallback_topics(ts_code, reason)


def _get_topics_and_news(ts_code: str) -> tuple[list[str], str]:
    """
    从 events.db 查询股票对应的题材和最新新闻。
    题材：优先手工补录（manual_topics.csv），其次 events layer，最后同花顺兜底；
    占位符（如 "** **"）按 NULL 处理。
    新闻：最近一条高相关度的 topic_name
    """
    manual = _get_manual_topics(ts_code)
    if not EVENTS_DB.exists():
        return _resolve_topics(ts_code, manual, []), ""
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
            return _resolve_topics(ts_code, manual, []), ""
        # 题材：取层级去重，最多3个
        seen: set[str] = set()
        topics: list[str] = []
        for r in rows:
            layer = normalize_topic(r[4])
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
        # 概念兜底时用同一条事件标题做相关性重排（如 "PCB..." → PCB概念优先）。
        return _resolve_topics(ts_code, manual, topics, str(best[0] or "")), news
    except Exception:  # noqa: BLE001
        return _resolve_topics(ts_code, manual, []), ""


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
        "bid_p2":      snap.bid_p2,
        "bid_v2":      snap.bid_v2,
        "ask_p2":      snap.ask_p2,
        "ask_v2":      snap.ask_v2,
        "seal_amount": round(snap.seal_amount / 1e4, 1),  # 万元
        "is_touched":  snap.is_touched,
        "is_sealed":   snap.is_sealed,
        "is_one_word": snap.is_one_word,
        "seal_state":  snap.seal_state,
        "tick_count":  snap.tick_count,
        # #49 集合竞价挂单强弱
        "pending_vol_spread": snap.pending_vol_spread,
        "pending_amt_spread": snap.pending_amt_spread,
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


@router.get("/stocks")
def list_stocks() -> dict:
    """统一行情列表：合并所有关注股票的完整字段（issue #33）。

    关注集合 = 昨日涨停 ∪ 今日触板/封板/一字板 ∪ 竞价涨停。
    每行合并：market 快照 + sector 实时（封板状态机）+ 连板 + 题材/新闻 + 竞价。
    """
    cache = mkt.tick_cache.get_all()
    rt_all = {}
    eng = sector_state.sector_engine
    if eng is not None:
        try:
            rt_all = eng.all_rt()
        except Exception:  # noqa: BLE001
            rt_all = {}

    # 关注集合：昨日涨停 ∪ 今日封板（stock_status + 快照）∪ 竞价涨停
    watch: set[str] = set(mkt.prev_limit_up.keys())
    watch |= set(mkt.auction_limit_up.keys())
    for ts, snap in cache.items():
        if snap.is_touched or snap.is_sealed or snap.is_one_word:
            watch.add(ts)

    # 从 stock_status（SQLite）加载封板股票的最新状态
    status_map = _load_stock_status(_today())
    watch |= set(status_map.keys())
    # 从 MarketSnapshotStore（共享内存）加载全市场快照（基础字段）
    snapshot_map = _load_snapshot()
    for sym, s in snapshot_map.items():
        if s.get("is_sealed") or s.get("is_one_word") or s.get("seal_state"):
            watch.add(sym)

    # 预热概念兜底（并行查询，避免逐行串行调用本地 API）
    try:
        from ..board.concepts import load_fallback_topics

        load_fallback_topics(watch)
    except Exception:  # noqa: BLE001
        pass

    stocks = [
        _build_stock_row(ts, cache.get(ts), rt_all.get(ts), status_map.get(ts), snapshot_map.get(ts))
        for ts in watch
    ]
    # 排序：封板优先 → 涨幅降序
    stocks.sort(key=lambda x: (not x["is_sealed"], -x["pct_chg"]))
    return {"stocks": stocks, "total": len(stocks)}


def _is_auction_time(ns: int) -> bool:
    """判断当日纳秒（0 点起算）是否在竞价时段。

    集合竞价 9:15-9:25，收盘竞价 14:57-15:00。
    """
    if ns <= 0:
        return False
    secs = ns // 1_000_000_000
    morning = 9 * 3600 + 15 * 60 <= secs < 9 * 3600 + 25 * 60
    afternoon = 14 * 3600 + 57 * 60 <= secs < 15 * 3600
    return morning or afternoon


def _build_stock_row(ts_code: str, snap, rt, status: dict | None = None, snapshot: dict | None = None) -> dict:
    """合并单只股票的关注字段（快照优先 → stock_status → 内存快照 fallback）。"""
    # 字段优先级：snapshot（全市场快照，最新）> status（stock_status，封板事件）> snap（内存）
    def _field(key: str, default=0.0):
        if snapshot is not None and snapshot.get(key) not in (None, "", 0.0):
            return snapshot.get(key)
        if status is not None and status.get(key) not in (None, "", 0.0):
            return status.get(key)
        return getattr(snap, key, default) if snap else default

    # issue #55：竞价/非竞价判断与计算（Python 端根据快照 tick 时间戳）
    # 原始 tick 数据只有快照有（stock_status/内存没有二档盘口和时间戳）
    tick_ns = int((snapshot or {}).get("tick_time_ns", 0) or 0)
    is_auction = _is_auction_time(tick_ns)
    bid_p1 = _field("bid_p1")
    ask_p1 = _field("ask_p1")
    pre_close = _field("pre_close")
    upper_limit = _field("upper_limit")
    bid_v2 = int((snapshot or {}).get("bid_v2", 0) or 0)
    ask_v2 = int((snapshot or {}).get("ask_v2", 0) or 0)

    # 现价/涨幅：竞价用 bid_p1（竞价撮合价），非竞价用 last_price
    raw_price = _field("price")
    if is_auction and bid_p1 > 0:
        price = bid_p1
        pct_chg = (bid_p1 - pre_close) / pre_close * 100 if pre_close > 0 else 0.0
    else:
        price = raw_price
        pct_chg = _field("pct_chg")

    # 封单/挂弹量：竞价挂单差（量差 + 金额差），非竞价封单金额（seal_amount 保留）
    if is_auction:
        pending_vol_spread = bid_v2 - ask_v2
        # 金额差：用一档价估算二档量（竞价时段二档价为空，见 issue #55）
        pending_amt_spread = round((bid_p1 * bid_v2 - ask_p1 * ask_v2) / 1e4, 2)
    else:
        pending_vol_spread = 0
        pending_amt_spread = None

    # 竞价涨停：竞价时段且 bid_p1 >= 涨停价（fallback 内存集合竞价集合）
    is_auction_limit = is_auction and upper_limit > 0 and bid_p1 >= upper_limit and int(_field("bid_v1")) > 0

    row: dict = {
        "ts_code": ts_code,
        "code": ts_code.split(".")[0],
        "name": _get_name(ts_code),
        "has_tick": snap is not None or status is not None or snapshot is not None,
        # 价格（竞价/非竞价已区分）
        "price": price,
        "pct_chg": round(pct_chg, 2),
        "upper_limit": upper_limit,
        "prev_close": pre_close,
        "open": _field("open"),
        "high": _field("high"),
        "low": _field("low"),
        # 盘口
        "bid_p1": bid_p1,
        "bid_v1": int(_field("bid_v1")),
        "ask_p1": ask_p1,
        "ask_v1": int(_field("ask_v1")),
        # 竞价挂单差（竞价时段有效；非竞价 pending_amt_spread=None 前端显示封单）
        "pending_vol_spread": pending_vol_spread,
        "pending_amt_spread": pending_amt_spread,
        # 封板（优先快照）
        "seal_state": _field("seal_state", "") or (getattr(rt, "seal_state", "") if rt else ""),
        "seal_amount": round(float(_field("seal_amount")) / 1e4, 1),  # 元→万元
        "first_touch_time": _field("first_touch_time", "") or (getattr(rt, "first_touch_time", "") if rt else ""),
        "first_seal_time": _field("first_seal_time", "") or (getattr(rt, "first_seal_time", "") if rt else ""),
        # 形态
        "is_touched": bool(_field("first_touch_time", "")) or (snap.is_touched if snap else False),
        "is_sealed": bool(snapshot.get("is_sealed")) if snapshot else (bool(status.get("is_sealed")) if status else (snap.is_sealed if snap else False)),
        "is_one_word": bool(snapshot.get("is_one_word")) if snapshot else (bool(status.get("is_one_word")) if status else (snap.is_one_word if snap else False)),
        # 连板
        "limit_times": mkt.prev_limit_up.get(ts_code, {}).get("limit_times") or 0,
        "prev_close_hist": mkt.prev_limit_up.get(ts_code, {}).get("close") or 0.0,
    }

    # 进板阶段（昨日连板 + 今日触板 → N进M）
    prev_times = row["limit_times"]
    if prev_times >= 1:
        today_n = prev_times + 1
        row["prev_times"] = prev_times
        row["today_n"] = today_n
        row["stage"] = f"{prev_times}进{today_n}" if row["is_touched"] else f"昨日{prev_times}板"
    else:
        row["prev_times"] = 0
        row["today_n"] = 0
        row["stage"] = ""

    # 竞价涨停状态（issue #55：Python 端根据快照 tick 时间戳 + bid_p1 判断；fallback 内存集合）
    row["auction_status"] = is_auction_limit or (ts_code in mkt.auction_limit_up)

    # 题材 + 新闻
    topics, news = _get_topics_and_news(ts_code)
    row["topics"] = topics
    row["news"] = news

    return row


@router.get("/bars")
def get_bars(
    code: str,
    trade_date: str,
    start_time: str | None = None,
    end_time: str | None = None
) -> dict:
    """查询指定股票的分钟 K 线数据
    
    Args:
        code: 股票代码（6位）
        trade_date: 交易日期 YYYYMMDD
        start_time: 起始时间 HH:MM:SS，默认 09:15:00
        end_time: 结束时间 HH:MM:SS，默认 15:00:00
    
    Returns:
        {"code": "600519", "trade_date": "20260911", "bars": [{time, open, high, low, close, volume, amount}, ...]}
    """
    from .bar_storage import BarStorage
    
    storage = BarStorage()
    bars_df = storage.query_bars(code, trade_date, start_time, end_time)
    
    # DataFrame → list of dict
    bars = bars_df.to_dict('records') if not bars_df.empty else []
    
    return {
        "code": code,
        "trade_date": trade_date,
        "bars": bars,
        "total": len(bars)
    }


@router.get("/bars/realtime")
def get_realtime_bars(
    code: str,
    trade_date: str,
    start_time: str | None = None,
    end_time: str | None = None
) -> dict:
    """查询实时 K 线数据（包含当前未完成 bar）
    
    适用于实盘/回放时的实时图表更新。
    
    Args:
        code: 股票代码（6位）
        trade_date: 交易日期 YYYYMMDD
        start_time: 起始时间 HH:MM:SS，默认 09:15:00
        end_time: 结束时间 HH:MM:SS，默认 15:00:00
    
    Returns:
        {
            "code": "600519",
            "trade_date": "20260911",
            "bars": [
                {time, open, high, low, close, volume, amount, completed: true},
                ...
                {time, open, high, low, close, volume, amount, completed: false}  # 当前未完成
            ],
            "total": 242
        }
    """
    from .bar_storage import BarStorage
    from .realtime_bar import realtime_bar_cache
    
    storage = BarStorage()
    
    # 1. 查询已完成的 bar（从 DuckDB）
    bars_df = storage.query_bars(code, trade_date, start_time, end_time)
    bars = bars_df.to_dict('records') if not bars_df.empty else []
    
    # 标记已完成
    for bar in bars:
        bar['completed'] = True
    
    # 2. 添加当前未完成 bar（从内存缓存）
    current_bar = realtime_bar_cache.get_current_bar(code)
    if current_bar:
        bar_time = current_bar['time']
        # 检查是否在时间范围内
        start = start_time or "09:15:00"
        end = end_time or "15:00:00"
        
        if start <= bar_time <= end:
            # 检查是否已存在（避免重复）
            if not any(b['time'] == bar_time for b in bars):
                bars.append(current_bar)
    
    return {
        "code": code,
        "trade_date": trade_date,
        "bars": bars,
        "total": len(bars)
    }


@router.get("/bars/cache-stats")
def get_cache_stats() -> dict:
    """获取实时 bar 缓存的统计信息（监控内存）
    
    Returns:
        {
            "window_count": 1523,
            "total_ticks": 15230,
            "estimated_memory_mb": 3.2,
            "current_minute": "14:35:00"
        }
    """
    from .realtime_bar import realtime_bar_cache
    return realtime_bar_cache.get_stats()


@router.get("/bars/realtime-v2")
def get_realtime_bars_v2(
    code: str,
    trade_date: str,
    start_time: str | None = None,
    end_time: str | None = None
) -> dict:
    """查询实时 bar（从内存存储，包含未完成 bar）
    
    使用 MemoryBarStore，比 v1 更快、更轻量。
    """
    from .memory_bar_store import memory_bar_store
    
    # 获取所有 bar（已完成 + 当前未完成）
    all_bars = memory_bar_store.get_realtime_bars(code, trade_date)
    
    # 过滤时间范围
    start = start_time or "09:15:00"
    end = end_time or "15:00:00"
    
    filtered_bars = [
        bar for bar in all_bars
        if start <= bar['time'] <= end
    ]
    
    return {
        "code": code,
        "trade_date": trade_date,
        "bars": filtered_bars,
        "total": len(filtered_bars)
    }


@router.get("/bars/store-stats")
def get_store_stats() -> dict:
    """获取内存存储统计信息"""
    from .memory_bar_store import memory_bar_store
    return memory_bar_store.get_stats()


@router.get("/events/bars")
async def stream_bar_events(request: Request):
    """SSE 推送 bar 更新（实时）
    
    前端订阅此端点，实时接收 bar 更新通知。
    
    示例：
        const eventSource = new EventSource('/api/market/events/bars');
        eventSource.addEventListener('bar_update', (e) => {
            const data = JSON.parse(e.data);
            console.log(data);  // {code, bar, completed}
        });
    """
    from .memory_bar_store import memory_bar_store
    import asyncio
    import json
    
    # 订阅消息队列
    queue = memory_bar_store.subscribe()
    
    async def event_generator():
        try:
            while True:
                # 检查客户端是否断开
                if await request.is_disconnected():
                    break
                
                try:
                    # 等待消息（30秒超时发送心跳）
                    message = await asyncio.wait_for(queue.get(), timeout=30.0)
                    data = json.dumps(message)
                    yield f"event: bar_update\ndata: {data}\n\n"
                
                except asyncio.TimeoutError:
                    # 发送心跳保持连接
                    yield ": keepalive\n\n"
        
        finally:
            # 清理订阅
            memory_bar_store.unsubscribe(queue)
    
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"  # Nginx 禁用缓冲
        }
    )


@router.get("/snapshot-static")
def get_static_snapshot(date: str) -> dict:
    """获取静态快照（盘前数据）
    
    Args:
        date: 交易日期 YYYYMMDD
    
    Returns:
        {
            "stocks": [...],
            "date": "20260911",
            "type": "static",
            "total": 5000,
            "snapshot_time": "09:15:00"
        }
    """
    from pathlib import Path
    import json
    from fastapi import HTTPException
    
    snapshot_path = Path(f"/nas/qsg_monitor/snapshots/{date}/pre_open.json")
    
    if not snapshot_path.exists():
        raise HTTPException(
            status_code=404,
            detail=f"日期 {date} 的快照不存在，请先生成快照"
        )
    
    try:
        with open(snapshot_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        
        stocks = data.get('stocks', [])
        
        return {
            "stocks": stocks,
            "date": date,
            "type": "static",
            "total": len(stocks),
            "snapshot_time": "09:15:00",
            "generated_at": data.get('generated_at', '')
        }
    
    except json.JSONDecodeError as e:
        raise HTTPException(
            status_code=500,
            detail=f"快照文件损坏: {e}"
        )


@router.get("/data-health")
def get_data_health() -> dict:
    """数据健康检查
    
    检查项：
    1. 昨日涨停数据是否加载
    2. 当前快照数据是否存在
    3. 回放状态
    
    Returns:
        {
            "all_passed": true,
            "checks": [
                {"check": "prev_limit_data", "passed": true, "message": "..."},
                {"check": "snapshot_data", "passed": true, "message": "..."}
            ]
        }
    """
    checks = []
    
    # 检查昨日涨停数据
    prev_limit_count = len(mkt.prev_limit_up)
    prev_limit_ok = prev_limit_count > 0
    checks.append({
        'check': 'prev_limit_data',
        'passed': prev_limit_ok,
        'message': f'昨日涨停数据: {prev_limit_count} 只' if prev_limit_ok else '昨日涨停数据未加载',
        'count': prev_limit_count
    })
    
    # 检查快照数据
    snapshot_count = len(mkt.tick_cache.get_all())
    snapshot_ok = snapshot_count > 0
    checks.append({
        'check': 'snapshot_data',
        'passed': snapshot_ok,
        'message': f'快照数据: {snapshot_count} 只' if snapshot_ok else '快照数据为空',
        'count': snapshot_count
    })
    
    # 检查 Bar 聚合器状态
    try:
        from .async_bar_cache import async_bar_aggregator
        bar_health = async_bar_aggregator.get_health()
        checks.append({
            'check': 'bar_aggregator',
            'passed': bar_health['healthy'],
            'message': 'Bar聚合器健康' if bar_health['healthy'] else f"Bar聚合器异常: {', '.join(bar_health['issues'])}",
            'stats': bar_health['stats'],
            'issues': bar_health['issues']
        })
    except Exception as e:
        checks.append({
            'check': 'bar_aggregator',
            'passed': False,
            'message': f'Bar聚合器检查失败: {e}'
        })
    
    # 检查回放状态（QuoteControl 单例由 app.main 启动时挂到 app.state，无模块级导出）
    try:
        from ..quote.router import _state_dict as quote_mode_dict

        mode_info = quote_mode_dict()
    except Exception as exc:  # noqa: BLE001
        checks.append({
            'check': 'replay_status',
            'passed': False,
            'message': f'回放状态读取失败: {exc}',
        })
    else:
        replay_running = bool(mode_info.get('running', False))
        checks.append({
            'check': 'replay_status',
            'passed': True,
            'message': f'回放状态: {"运行中" if replay_running else "已停止"}',
            'running': replay_running,
            'mode': mode_info.get('mode', 'unknown'),
        })
    
    all_passed = all(c['passed'] for c in checks)
    
    return {
        'all_passed': all_passed,
        'timestamp': datetime.now().isoformat(),
        'checks': checks,
        'summary': {
            'prev_limit_count': prev_limit_count,
            'snapshot_count': snapshot_count,
        }
    }
