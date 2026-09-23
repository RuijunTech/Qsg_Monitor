"""看板逐列取数：按 columns.py 的契约从权威来源读取，不做数值推算。

三条硬规则（见 docs/design/board/board-contract.md §2）：
1. 每列只有一个权威来源；来源缺失时返回 None/[]，**不得**用公式兜底出数值
   （旧实现的 ``score = pct*5 + 25`` 正是此类兜底）。
2. 允许的降级只发生在「同一语义、不同载体」之间，且**按来源整体切换**（盘中值：
   shm 全市场快照 → stock_status 封板事件时点值），不得逐字段拼两个口径的值。
3. 历史日期只读落库数据；内存态降级仅在 ``date == 今日`` 时启用。
4. 0 是合法值（平盘涨幅、尚无成交额），缺失必须写 NULL；落库端不得用 0.0 兜底缺字段。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

EVENTS_DB = Path(os.getenv("EVENTS_DB", "/nas/event-stocks-cj/events.db"))
SNAPSHOT_SEGMENT = os.getenv("MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_aggregation_snapshot")

# Tushare circ_mv 单位为万元，看板列统一为元
WAN_YUAN = 1e4


def today() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")


def immutable_db_path() -> str:
    return os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db")


# 缺省交易日取值时查看的按日表（与写入端同一批表）
TRADE_DATE_TABLES: tuple[str, ...] = ("daily_limit", "auction_limit", "stock_status")


def latest_trade_date() -> str:
    """最近有看板数据的交易日（<= 今日）；无库/无数据时回退日历今日。

    供 ``/board/panels`` 缺省 ``?date=`` 使用：写入端按交易日落库（实盘取 trade_cal
    最近交易日、回放取回放日期），读取端缺省必须落在同一个键上，否则非交易日会取不到
    「昨日涨停」，连板/首板分组整体退化为「一律首板」。
    """
    today_str = today()
    dates: list[str] = []
    for table in TRADE_DATE_TABLES:
        for row in _select(table, "MAX(trade_date) AS trade_date", "1=1", ()):
            value = str(row["trade_date"] or "")
            if value and value <= today_str:
                dates.append(value)
    return max(dates) if dates else today_str


# ── 结果类型 ──────────────────────────────────────────────────────────────────


@dataclass
class BoardFacts:
    """单只标的的看板事实集合（每个字段对应一列，未取到即 None）。"""

    ts_code: str
    code: str
    name: str = ""
    # 盘前（Tushare limit_list_d / daily_basic / stock_basic）
    prev_limit_times: int = 0
    prev_limit_type: str = ""
    prev_close: float | None = None
    float_mv: float | None = None  # 元
    # 竞价快照（09:25）
    auction_price: float | None = None
    auction_upper_limit: float | None = None  # 09:25 那一刻的涨停价（与 bid_p 同行）
    auction_pct: float | None = None
    auction_amount: float | None = None
    auction_time: str | None = None
    # 盘中（聚合层 seal-signal / 全市场快照）
    price: float | None = None
    pct_chg: float | None = None
    # 当日开盘 / 最高 / 最低价：唯一来源 stock_status（seal-signal 事件时点值），
    # 全市场快照槽位不含这三项（契约 §3.2「四价」）
    open: float | None = None
    high: float | None = None
    low: float | None = None
    amount: float | None = None  # 元
    upper_limit: float | None = None
    seal_amount: float | None = None  # 元
    seal_state: str = ""
    is_sealed: bool = False
    is_touched: bool = False
    first_touch_time: str = ""
    first_seal_time: str = ""
    zhaban_count: int = 0
    # 题材/事件
    topics: list[str] = field(default_factory=list)
    reason: str | None = None
    news: str | None = None
    # 策略计算任务产出（strategy_id → {score, seal_prob}；表归属由 groups 按 strategy_id 精确匹配）
    strategy_scores: dict[str, dict[str, float | None]] = field(default_factory=dict)


# ── SQLite 读取 ───────────────────────────────────────────────────────────────


def _select(table: str, columns: str, where: str, params: tuple[Any, ...]) -> list[sqlite3.Row]:
    """读 immutable.db；库或表不存在时返回空（不抛异常，不阻断看板）。"""
    path = immutable_db_path()
    if not Path(path).exists():
        return []
    try:
        conn = sqlite3.connect(path, timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(
                f"SELECT {columns} FROM {table} WHERE {where}", params
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("board: 读取 %s 失败: %s", table, exc)
        return []


def _number(value: Any) -> float | None:
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def _first(*values: Any) -> float | None:
    """按顺序取第一个可解析的值（保留 0.0 这类合法值，区别于 ``or`` 链）。"""
    for value in values:
        number = _number(value)
        if number is not None:
            return number
    return None


def _int(value: Any, default: int = 0) -> int:
    number = _number(value)
    return int(number) if number is not None else default


# ── 盘前来源 ──────────────────────────────────────────────────────────────────


def load_prev_limit(trade_date: str) -> dict[str, dict[str, Any]]:
    """昨日涨跌停（Tushare limit_list_d 盘前落库）。

    权威源：immutable.db.daily_limit；降级：market_state.prev_limit_up（仅当日实时）。
    """
    rows = _select(
        "daily_limit", "ts_code, limit_type, limit_times, close, name", "trade_date = ?", (trade_date,)
    )
    result = {
        str(row["ts_code"]): {
            "limit_type": str(row["limit_type"] or ""),
            "limit_times": _int(row["limit_times"]),
            "close": _number(row["close"]),
            "name": str(row["name"] or ""),
        }
        for row in rows
    }
    if result or trade_date != today():
        return result
    from ..market import state as market_state

    return {
        ts: {
            "limit_type": str(meta.get("limit") or ""),
            "limit_times": _int(meta.get("limit_times"), 1),
            "close": _number(meta.get("close")),
            "name": str(meta.get("name") or ""),
        }
        for ts, meta in market_state.prev_limit_up.items()
    }


def load_names(trade_date: str) -> dict[str, str]:
    """股票名称（Tushare stock_basic 盘前落库；降级 market_state.stock_names）。"""
    rows = _select("stock_basic", "ts_code, name", "name IS NOT NULL AND name != ''", ())
    names = {str(row["ts_code"]): str(row["name"]) for row in rows}
    if names:
        return names
    from ..market import state as market_state

    return dict(market_state.stock_names)


def load_float_mv() -> dict[str, float]:
    """流通市值（元）。产出方：Tushare daily_basic.circ_mv，由 HistCache 盘前构建（单位万元）。"""
    from ..sector import state as sector_state

    engine = sector_state.sector_engine
    data = getattr(getattr(engine, "hist_cache", None), "data", None)
    if not isinstance(data, dict):
        return {}
    result: dict[str, float] = {}
    for ts_code, hist in data.items():
        circ_mv = _number(getattr(hist, "float_mv", None))
        if circ_mv and circ_mv > 0:
            result[ts_code] = circ_mv * WAN_YUAN
    return result


def load_prev_amount() -> dict[str, float]:
    """昨交易日成交额（元）。来源：HistCache.data[*].prev_amount（万元，按 limit_date 精确取）。"""
    from ..sector import state as sector_state

    engine = sector_state.sector_engine
    data = getattr(getattr(engine, "hist_cache", None), "data", None)
    if not isinstance(data, dict):
        return {}
    result: dict[str, float] = {}
    for ts_code, hist in data.items():
        amount = _number(getattr(hist, "prev_amount", None))
        if amount and amount > 0:
            result[ts_code] = amount * WAN_YUAN
    return result


# ── 竞价快照（09:25） ─────────────────────────────────────────────────────────


def load_auction(trade_date: str) -> dict[str, dict[str, Any]]:
    """09:25 竞价快照。权威源：immutable.db.auction_limit；降级：内存竞价快照。"""
    rows = _select(
        "auction_limit",
        "ts_code, bid_p, upper_limit, time, pre_close, pct_chg, amount",
        "trade_date = ?",
        (trade_date,),
    )
    if rows:
        return {str(row["ts_code"]): dict(row) for row in rows}
    if trade_date != today():
        return {}
    from ..market import state as market_state

    return dict(getattr(market_state, "auction_snapshot", {}) or {})


# ── 盘中来源（聚合层） ────────────────────────────────────────────────────────


def load_seal_status(trade_date: str) -> dict[str, dict[str, Any]]:
    """聚合层封板事件状态。权威源：immutable.db.stock_status；降级：内存 tick 快照。

    注意：本表只覆盖**当日产生过封板/炸板/回封事件**的标的（聚合层 SealSignal 只在
    状态边沿 emit）。「曾触板但从未封板」的标的没有本表行，它们的 is_touched 由
    ``_build_facts`` 用快照价格 ≥ 涨停价推出，但**首触时间不会落库**（见契约 §8）。
    """
    rows = _select("stock_status", "*", "trade_date = ?", (trade_date,))
    if rows:
        return {str(row["ts_code"]): dict(row) for row in rows}
    if trade_date != today():
        return {}
    from ..market import state as market_state

    return {
        ts: {
            "price": snap.price,
            "pct_chg": snap.pct_chg,
            "upper_limit": snap.upper_limit,
            "pre_close": snap.pre_close,
            "bid_p1": snap.bid_p1,
            "bid_v1": snap.bid_v1,
            "seal_amount": snap.seal_amount,
            "seal_state": snap.seal_state,
            "is_sealed": snap.is_sealed,
            "first_touch_time": snap.first_touch_time,
            "first_seal_time": snap.first_seal_time,
            "zhaban_count": snap.zhaban_count,
        }
        for ts, snap in market_state.tick_cache.get_all().items()
    }


def load_market_snapshot() -> dict[str, dict[str, Any]]:
    """聚合层全市场快照（共享内存）。含 amount（累计成交额，元）。"""
    from ..persistence.snapshot_reader import MarketSnapshotReader

    reader = MarketSnapshotReader(SNAPSHOT_SEGMENT)
    if not reader.open():
        return {}
    try:
        return reader.read_snapshots()
    except Exception as exc:  # noqa: BLE001
        logger.warning("board: 读取共享内存快照失败: %s", exc)
        return {}
    finally:
        reader.close()


# ── 题材 / 事件 ───────────────────────────────────────────────────────────────


def load_topics(ts_code: str) -> list[str]:
    """概念题材名（最多 3 个）。产出方：题材引擎 topic_window（按热度排序）。"""
    from ..sector import state as sector_state

    window = getattr(sector_state.sector_engine, "topic_window", None)
    if window is None:
        return []
    try:
        topic_codes = window.get_topics_for_stock(ts_code)
    except Exception as exc:  # noqa: BLE001
        logger.warning("board: 读取题材失败 %s: %s", ts_code, exc)
        return []
    scored: list[tuple[float, str]] = []
    for topic_code in topic_codes[:5]:
        meta = window.topics.get(topic_code, {})
        if meta.get("active") and meta.get("name"):
            hot = meta.get("member_meta", {}).get(ts_code, {}).get("hot_num", 0)
            scored.append((_number(hot) or 0.0, str(meta["name"])))
    scored.sort(reverse=True)
    return [name for _, name in scored[:3]]


def load_event_contexts(ts_codes: Iterable[str]) -> dict[str, dict[str, Any]]:
    """事件上下文（异动原因 / 新闻 / 概念降级源）。产出方：外部事件库 events.db。

    返回 ``{ts_code: {"topics": [...], "reason": str|None, "news": str|None}}``。
    """
    codes = [code for code in dict.fromkeys(ts_codes) if code]
    if not codes or not EVENTS_DB.exists():
        return {}
    placeholders = ",".join("?" for _ in codes)
    try:
        conn = sqlite3.connect(EVENTS_DB)
        conn.row_factory = sqlite3.Row
        try:
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(event_stocks)")}
            if "code" not in columns:
                return {}
            picked = [c for c in ("code", "topic_name", "calendar_day", "layer", "reason", "title") if c in columns]
            rows = conn.execute(
                f"SELECT {', '.join(picked)} FROM event_stocks WHERE code IN ({placeholders}) "
                "AND (main_id = primary_main_id OR main_id IS NULL) "
                "ORDER BY calendar_day DESC",
                tuple(codes),
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("board: 读取 events.db 失败: %s", exc)
        return {}

    contexts: dict[str, dict[str, Any]] = {}
    for row in rows:
        data = dict(row)
        ts_code = str(data.get("code") or "")
        if not ts_code:
            continue
        context = contexts.setdefault(ts_code, {"topics": [], "reason": None, "news": None})
        if context["reason"] and context["news"] and len(context["topics"]) >= 3:
            continue  # 该标的字段已取满（按 calendar_day 降序，先到即最新）
        layer = str(data.get("layer") or "").strip()
        if layer and layer not in context["topics"] and len(context["topics"]) < 3:
            context["topics"].append(layer)
        if context["reason"] is None and data.get("reason"):
            context["reason"] = str(data["reason"]).strip() or None
        if context["news"] is None:
            title = data.get("title") or data.get("topic_name")
            if title:
                context["news"] = _format_news(str(title), data.get("calendar_day"))
    return contexts


def _format_news(title: str, calendar_day: Any) -> str:
    """新闻标题截断 + 事件距今标签（与 /market 口径一致）。"""
    text = title[:28]
    if not calendar_day:
        return text
    try:
        age = (datetime.now(ZoneInfo("Asia/Shanghai")).date() - datetime.fromisoformat(str(calendar_day)[:10]).date()).days
    except (TypeError, ValueError):
        return text
    return f"{text}({age}天前)" if age > 3 else text


# ── 策略计算任务产出（得分 / 封板概率） ───────────────────────────────────────


def load_strategy_scores(trade_date: str) -> dict[tuple[str, str], dict[str, float | None]]:
    """策略打分。产出方：策略计算任务经策略输出端点落库（strategy_score）。"""
    rows = _select(
        "strategy_score", "ts_code, strategy_id, score, seal_prob", "trade_date = ?", (trade_date,)
    )
    return {
        (str(row["ts_code"]), str(row["strategy_id"])): {
            "score": _number(row["score"]),
            "seal_prob": _number(row["seal_prob"]),
        }
        for row in rows
    }


# ── 汇总 ──────────────────────────────────────────────────────────────────────


def collect(trade_date: str) -> list[BoardFacts]:
    """汇总当日全部看板事实（关注集合内，逐列取数）。"""
    live = trade_date == today()
    prev_limit = load_prev_limit(trade_date)
    names = load_names(trade_date)
    auction = load_auction(trade_date)
    status = load_seal_status(trade_date)
    snapshot = load_market_snapshot() if live else {}
    float_mv = load_float_mv()
    scores = load_strategy_scores(trade_date)

    watch: set[str] = set(prev_limit) | set(auction) | set(status)
    watch |= {ts for ts, _ in scores}
    for ts, snap in snapshot.items():
        upper = _number(snap.get("upper_limit")) or 0.0
        price = _number(snap.get("price")) or 0.0
        if snap.get("is_sealed") or snap.get("seal_state") or (upper > 0 and price >= upper):
            watch.add(ts)

    events = load_event_contexts(watch)
    facts: list[BoardFacts] = []
    for ts_code in sorted(watch):
        if not ts_code:
            continue
        facts.append(_build_facts(ts_code, prev_limit, names, auction, status, snapshot, float_mv, scores, events))
    return facts


def _build_facts(
    ts_code: str,
    prev_limit: dict[str, dict[str, Any]],
    names: dict[str, str],
    auction: dict[str, dict[str, Any]],
    status: dict[str, dict[str, Any]],
    snapshot: dict[str, dict[str, Any]],
    float_mv: dict[str, float],
    scores: dict[tuple[str, str], dict[str, float | None]],
    events: dict[str, dict[str, Any]],
) -> BoardFacts:
    """合并单只标的的各来源字段（降级链见 §3）。"""
    prev = prev_limit.get(ts_code, {})
    seal = status.get(ts_code, {})
    snap = snapshot.get(ts_code, {})
    auc = auction.get(ts_code, {})
    event = events.get(ts_code, {})

    # 盘中值来源按来源整体切换，不逐字段混用两个口径：
    #   1) shm 全市场快照——仅当日有、每 tick 更新，是实时值的权威源；
    #   2) stock_status——封板事件时点值，历史日期的唯一来源，也是快照不可用时的降级源。
    # 快照 price 不可用（<=0，如开盘前/竞价撮合前）时整体回落到 stock_status，
    # 否则 0.0 会遮蔽 stock_status 里的真实价格。
    def _usable_price(source: dict[str, Any]) -> bool:
        value = _number(source.get("price"))
        return value is not None and value > 0

    intraday_source = snap if _usable_price(snap) else seal

    def intraday(key: str) -> float | None:
        return _number(intraday_source.get(key))

    price = intraday("price")
    if price is not None and price <= 0:
        price = None  # 最新价：0 不是合法成交价，按缺失处理（缺失→null→前端 '-'）
    upper_limit = intraday("upper_limit")
    is_sealed = bool(snap.get("is_sealed")) or bool(seal.get("is_sealed"))
    first_touch = str(seal.get("first_touch_time") or "")
    is_touched = bool(first_touch) or is_sealed or (
        price is not None and upper_limit is not None and upper_limit > 0 and price >= upper_limit
    )
    # 涨幅依赖可用价：没有可用价时来源里的 0.0 是「不可计算」而非平盘，按缺失处理
    pct_chg = intraday("pct_chg") if price is not None else None

    def day_price(key: str) -> float | None:
        """当日开/高/低价：只读 stock_status 口径，<=0 不是合法价，按缺失处理（§3.1）。"""
        value = _number(seal.get(key))
        return value if value is not None and value > 0 else None

    return BoardFacts(
        ts_code=ts_code,
        code=ts_code.split(".")[0],
        name=names.get(ts_code) or str(prev.get("name") or "") or ts_code.split(".")[0],
        prev_limit_times=_int(prev.get("limit_times")),
        prev_limit_type=str(prev.get("limit_type") or ""),
        prev_close=_first(snap.get("pre_close"), seal.get("pre_close"), prev.get("close")),
        float_mv=float_mv.get(ts_code),
        auction_price=_number(auc.get("bid_p")),
        auction_upper_limit=_number(auc.get("upper_limit")),
        auction_pct=_number(auc.get("pct_chg")),
        auction_amount=_number(auc.get("amount")),
        auction_time=str(auc.get("time") or "") or None,
        price=price,
        pct_chg=pct_chg,
        open=day_price("open"),
        high=day_price("high"),
        low=day_price("low"),
        amount=_number(snap.get("amount")),
        upper_limit=upper_limit,
        seal_amount=intraday("seal_amount"),
        seal_state=str(snap.get("seal_state") or seal.get("seal_state") or ""),
        is_sealed=is_sealed,
        is_touched=is_touched,
        first_touch_time=first_touch,
        first_seal_time=str(seal.get("first_seal_time") or ""),
        zhaban_count=_int(seal.get("zhaban_count")),
        topics=load_topics(ts_code) or list(event.get("topics") or []),
        reason=event.get("reason"),
        news=event.get("news"),
        strategy_scores={sid: dict(value) for (code, sid), value in scores.items() if code == ts_code},
    )
