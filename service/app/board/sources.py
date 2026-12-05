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

import csv
import functools
import itertools
import logging
import os
import re
import sqlite3
import threading
import time
import weakref
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from ..score.types import STRATEGY_ID_LIMIT_UP_V1
from ..scoring.cutover import runtime_mode
from ..topics import normalize_topic
from .concepts import load_fallback_topics

logger = logging.getLogger(__name__)

EVENTS_DB = Path(os.getenv("EVENTS_DB", "/nas/event-stocks-cj/events.db"))
SNAPSHOT_SEGMENT = os.getenv("MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_aggregation_snapshot")

# Tushare circ_mv / float_share 单位为万元，看板列统一为元
WAN_YUAN = 1e4
# Tushare daily.amount 单位为**千元**（注意不是万元），看板列统一为元
QIAN_YUAN = 1e3


def today() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")


def immutable_db_path() -> str:
    return os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db")


# 看板页面展示的 6 张快照表（回放切换时清空，避免 live/上次回放残留）
BOARD_SNAPSHOT_TABLES: tuple[str, ...] = (
    "first_board_auction_snapshot",
    "first_board_intraday_snapshot",
    "consecutive_auction_snapshot",
    "consecutive_intraday_snapshot",
    "capacity_mode_snapshot",
    "tipping_mode_snapshot",
)


def reset_board_snapshots(trade_date: str) -> int:
    """清空指定交易日的 6 张看板快照表，返回删除行数。

    用于**回放切换**：后端初始 live 阶段（从 MDBX 续传游标、全速）会先写入一批盘中行，
    切回放时若不清理，页面会残留 live 时点的旧数据（如"回放还在 09:02、表里却有 10:54 行"）。
    """
    if not trade_date:
        return 0
    path = immutable_db_path()
    if not Path(path).exists():
        return 0
    deleted = 0
    try:
        conn = sqlite3.connect(path, timeout=30)
        try:
            for table in BOARD_SNAPSHOT_TABLES:
                try:
                    cur = conn.execute(f"DELETE FROM {table} WHERE trade_date = ?", (trade_date,))
                    deleted += cur.rowcount or 0
                except sqlite3.OperationalError:
                    continue  # 表尚未建
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("board: 清空 %s 快照表失败: %s", trade_date, exc)
        return 0
    if deleted:
        logger.info("board: 清空 %s 看板快照 %d 行（回放切换）", trade_date, deleted)
    return deleted


#: 回放重算分数时需要清空的表（模型分数 + 旧链路分数）。
SCORE_SNAPSHOT_TABLES: tuple[str, ...] = ("model_score_latest", "strategy_score")


def reset_score_snapshots(trade_date: str) -> int:
    """清空指定交易日的模型/旧链路分数，返回删除行数。

    用于**回放切换**：这些分数是实盘当天（或上一次回放）写入的，包含未来信息；
    不清空会让看板分数列显示收盘附近的值（lookahead）。清空后由 MultiRunner
    用回放因子重新出分。入池只看行情/池条件，不依赖分数。

    只删给定交易日；其它日期与 `model_score_close`（盘后终值表）不动。
    """
    if not trade_date:
        return 0
    path = immutable_db_path()
    if not Path(path).exists():
        return 0
    deleted = 0
    try:
        conn = sqlite3.connect(path, timeout=30)
        try:
            for table in SCORE_SNAPSHOT_TABLES:
                try:
                    cur = conn.execute(f"DELETE FROM {table} WHERE trade_date = ?", (trade_date,))
                    deleted += cur.rowcount or 0
                except sqlite3.OperationalError:
                    continue  # 表尚未建
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("board: 清空 %s 分数表失败: %s", trade_date, exc)
        return 0
    if deleted:
        logger.info("board: 清空 %s 分数 %d 行（回放重算）", trade_date, deleted)
    return deleted


# ── 缺省交易日 ────────────────────────────────────────────────────────────────


def panels_trade_date() -> str:
    """看板缺省交易日：**回放取回放日，实盘取日历今日**（Asia/Shanghai）。

    实盘只显示当日数据：盘前、非交易日或当日行情链路尚未产出时，各表一律为空，
    **不回落上一交易日**——回落会把昨日行情当成今日展示（行情日期、读数全是昨天的）。
    要看某个历史日期必须显式传 ``?date=YYYYMMDD``。

    回放：与写入端 ``signal_ingest`` 的 ``_date``（快照表按该日期落库）对齐，
    否则 SSE 永远读“今天”的表 → 回放日的数据看不到。

    2026-09-30 产品决定（实盘口径），取代原 ``latest_trade_date()``（取 ``daily_limit`` /
    ``auction_limit`` / ``stock_status`` 三表 ``MAX(trade_date) <= 今日``）。
    """
    # 回放：跟随回放日（与 `main.py::_current_trade_date()` / 快照写入端一致）。
    # 惰性 import 避免 board 与 state 的导入环。
    from .. import state as app_state

    sig = getattr(app_state, "signal_ingest", None)
    if sig is not None and getattr(sig, "mode", "") == "replay" and getattr(sig, "date", ""):
        return sig.date
    return today()


def board_dates(limit: int = 30) -> list[dict[str, Any]]:
    """库里有看板数据的最近 ``limit`` 个交易日（降序，带当日落库行数）。

    只统计 ``BOARD_SNAPSHOT_TABLES``（6 张展示表），与 `/quote/mode` 的
    ``available_dates``（扫 MDBX 目录）是两回事：后者只说明“那天有行情数据”，
    这里只列出**真的能在看板展示**的日期（前端的「交易日」下拉用）。

    纯读：库/表不存在或读失败均返回空列表（不阻断页面）。
    """
    path = immutable_db_path()
    if not Path(path).exists():
        return []
    union = " UNION ALL ".join(
        f"SELECT trade_date, COUNT(*) AS n FROM {table} GROUP BY trade_date"
        for table in BOARD_SNAPSHOT_TABLES
    )
    sql = (
        f"SELECT trade_date, SUM(n) AS rows FROM ({union}) "
        "GROUP BY trade_date ORDER BY trade_date DESC LIMIT ?"
    )
    try:
        conn = sqlite3.connect(path, timeout=30)
        try:
            return [
                {"trade_date": str(row[0]), "rows": int(row[1] or 0)}
                for row in conn.execute(sql, (max(1, int(limit)),))
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("board: 读取可用交易日失败: %s", exc)
        return []


# ── 结果类型 ──────────────────────────────────────────────────────────────────


@dataclass
class BoardFacts:
    """单只标的的看板事实集合（每个字段对应一列，未取到即 None）。"""

    ts_code: str
    code: str
    name: str = ""
    # 盘前（Tushare limit_list_d / daily_basic / stock_basic）
    prev_limit_times: int = 0
    # 首板/连板判定：最近实际交易日是否涨停（1/0/None）
    prev_limit_up: int | None = 0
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
    # 打分产出（{score, seal_prob}）；按 trade_date + ts_code + 当前生效打分链路匹配
    strategy_scores: dict[str, float | None] = field(default_factory=dict)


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


# ── 同帧读取去重 ─────────────────────────────────────────────────────────────
#
# 看板一帧要构建 6 张表，每张表各自读一遍名称/竞价/得分/日线（同一批静态表），
# 2Hz 推送下 35 次 `_select` 里有 27 次是重复查询（实测一帧 85ms，占总 CPU ~20%）。
# `read_scope()` 负责**同一帧/同一轮**内去重；跨轮次的复用由 `_read_cached` 负责
# （带写库失效，见下方「跨轮次缓存」）。

_SCOPE = threading.local()


@contextmanager
def read_scope():
    """进入“帧内读取缓存”作用域（可嵌套）；离开时丢弃缓存。"""
    stack = getattr(_SCOPE, "stack", None)
    if stack is None:
        stack = _SCOPE.stack = []
    stack.append({})
    try:
        yield
    finally:
        stack.pop()


def _scope_cached(fn):
    """作用域内按 `(函数, 参数)` 记忆化；不在作用域内则直通。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        stack = getattr(_SCOPE, "stack", None)
        if not stack:
            return fn(*args, **kwargs)
        cache = stack[-1]
        key = (fn.__name__, args, tuple(sorted(kwargs.items())))
        try:
            return cache[key]
        except KeyError:
            value = fn(*args, **kwargs)
            cache[key] = value
            return value

    return wrapper


# ── 跨轮次缓存（静态来源） ──────────────────────────────────────────────────
#
# `read_scope` 只在**同一轮**内去重；而看板每 0.5s 有两轮独立取数
# （broadcast.build_panels 推 SSE、signal_ingest._update_tables 写快照表），
# 静态来源（stock_basic / daily_limit / auction_limit / HistCache）一天只变
# 一两次，重复读纯属浪费（实测 22ms/轮，其中 auction_limit 11.7ms、
# stock_basic 6.4ms）。所以再叠一层**跨轮次**缓存：
#
#   * 写库处调用 `invalidate_board_reads()` 立即失效（即时准确）；
#   * TTL `BOARD_READ_CACHE_TTL`（默认 30s）兜底：跨进程写库或漏挂钩子时
#     最多陈旧这么久；设 0 关闭缓存。
#
# 约定：缓存值是**共享对象，调用方只读**（现有调用点均为 `.get()` 取数）。

READ_CACHE_TTL = float(os.getenv("BOARD_READ_CACHE_TTL", "30"))
_read_cache: dict[tuple[Any, ...], tuple[float, Any]] = {}
_read_cache_lock = threading.Lock()
# 引擎实例身份：id -> (weakref, 递增 token)。见 `_sector_engine_key`。
_engine_keys: dict[int, tuple[weakref.ref[Any], int]] = {}
_engine_key_lock = threading.Lock()
_engine_key_seq = itertools.count(1)


def invalidate_board_reads() -> None:
    """清空跨轮次缓存。**写库后必须调用**（bootstrap/竞价落库/题材重建等）。"""
    with _read_cache_lock:
        _read_cache.clear()


def _read_cached(fn=None, *, extra=None):
    """跨轮次缓存（按 `函数名 + 参数 + immutable.db 路径` 作键）。

    必须在 `_scope_cached` **内层**（先帧内去重，再跨轮次命中）。
    ``extra`` 用于把“另一份来源的身份”也纳入键（如 `sector_engine` 实例 id）。
    """

    def deco(f):
        @functools.wraps(f)
        def wrapper(*args, **kwargs):
            if READ_CACHE_TTL <= 0:  # 关闭缓存（排查/测试用）
                return f(*args, **kwargs)
            key = (
                f.__name__,
                args,
                tuple(sorted(kwargs.items())),
                immutable_db_path(),
                extra() if extra is not None else None,
            )
            now = time.monotonic()
            with _read_cache_lock:
                hit = _read_cache.get(key)
            if hit is not None and hit[0] > now:
                return hit[1]
            value = f(*args, **kwargs)  # 取数放在锁外：sqlite 读不阻塞其它线程
            with _read_cache_lock:
                if len(_read_cache) > 64:  # 日期/参数变化时不无限堆积
                    _read_cache.clear()
                _read_cache[key] = (now + READ_CACHE_TTL, value)
            return value

        return wrapper

    return deco(fn) if fn is not None else deco


def _sector_engine_key() -> int | None:
    """题材引擎实例身份：引擎被换掉（重建/切回放）时让市值/股本缓存自然失效。

    返回递增 token 而不是 ``id(engine)``：旧引擎释放后 CPython 可能把同一地址复用给
    新引擎，``id`` 会碰撞导致缓存命中旧数据。token 按弱引用关联，对象死了就换号。
    （引擎本身 unhashable，不能直接把它／``weakref`` 放进缓存键。）
    """
    from ..sector import state as sector_state

    engine = getattr(sector_state, "sector_engine", None)
    if engine is None:
        return None
    with _engine_key_lock:
        entry = _engine_keys.get(id(engine))
        if entry is not None and entry[0]() is engine:
            return entry[1]
        if len(_engine_keys) > 16:  # 清掉已回收的引擎，避免长跑累积
            for stale in [k for k, v in _engine_keys.items() if v[0]() is None]:
                del _engine_keys[stale]
        token = next(_engine_key_seq)
        _engine_keys[id(engine)] = (weakref.ref(engine), token)
        return token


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


def _positive(value: Any) -> float | None:
    """>0 才是合法价（0/负是「尚无成交」或脏值），按缺失处理（契约 §2 规则 4 的唯一例外）。"""
    number = _number(value)
    return number if number is not None and number > 0 else None


# ── 盘前来源 ──────────────────────────────────────────────────────────────────
#
# 只缓存**库读部分**（`_*_from_db`）；内存降级源（`market_state.*`）是盘中实时态，
# 不能跨轮次缓存（否则 09:25 前后的竞价/昨日涨停会冻住 TTL 秒）。


@_read_cached
def _prev_limit_from_db(trade_date: str) -> dict[str, dict[str, Any]]:
    rows = _select(
        "daily_limit", "ts_code, limit_type, limit_times, close, name", "trade_date = ?", (trade_date,)
    )
    return {
        str(row["ts_code"]): {
            "limit_type": str(row["limit_type"] or ""),
            "limit_times": _int(row["limit_times"]),
            "close": _number(row["close"]),
            "name": str(row["name"] or ""),
        }
        for row in rows
    }


@_scope_cached
def load_prev_limit(trade_date: str) -> dict[str, dict[str, Any]]:
    """昨日涨跌停（Tushare limit_list_d 盘前落库）。

    权威源：immutable.db.daily_limit；降级：market_state.prev_limit_up（仅当日实时）。
    """
    result = _prev_limit_from_db(trade_date)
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


class _DefaultZeroMap(dict[str, int | None]):
    """历史回放回退：缺失股票按 0（未涨停）处理，而不是 None。"""

    def get(self, key: str, default: int | None = None) -> int | None:
        return super().get(key, 0 if default is None else default)


@_scope_cached
def load_limit_state(trade_date: str) -> dict[str, int | None]:
    """首板/连板判定的二值状态：``{ts_code: 1 | 0 | None}``。

    - 内存中有 ``market_state.prev_limit_state``（live 由 stock_last_limit 装载，
      replay 由 load_for_trade_date 派生）→ 直接使用。
    - 内存为空且是历史/回放日期 → 回退旧的 ``daily_limit`` 语义：
      有 U 行=1，其余（含缺失/ D / Z）=0。
    - 内存为空且是今日 → 返回空 map（unknown），避免数据未就绪时误判首板。

    历史回退返回 ``defaultdict(int)``：缺失股票按 0 处理，与旧版
    ``limit_times`` 缺失=0 的口径一致；live 表则包含全市场行，缺失=unknown。
    """
    from ..market import state as market_state

    if market_state.prev_limit_state and market_state.prev_limit_state_date:
        return market_state.prev_limit_state
    if trade_date == today():
        return {}

    result: dict[str, int | None] = _DefaultZeroMap()
    for code, row in load_prev_limit(trade_date).items():
        result[code] = 1 if row.get("limit_type") == "U" else 0
    return result


@_read_cached
def _auction_freeze_meta(table: str, trade_date: str) -> bool:
    rows = _select(
        "auction_freeze_meta",
        "row_count",
        "trade_date = ? AND table_name = ?",
        (trade_date, table),
    )
    return bool(rows)


@_read_cached
def _auction_frozen_codes(table: str, trade_date: str) -> frozenset[str]:
    rows = _select(
        "auction_frozen",
        "ts_code",
        "trade_date = ? AND table_name = ?",
        (trade_date, table),
    )
    return frozenset(str(row["ts_code"]) for row in rows)


@_scope_cached
def load_auction_frozen(table: str, trade_date: str) -> frozenset[str] | None:
    """竞价表 09:30 冻结成员；未冻结返回 None（空集合=已冻结且为空）。"""
    if not _auction_freeze_meta(table, trade_date):
        return None
    return _auction_frozen_codes(table, trade_date)


def save_auction_frozen(
    table: str,
    trade_date: str,
    codes: Iterable[str],
) -> int:
    """写入竞价表冻结成员（幂等：同 (table, trade_date) 整体替换）。"""
    code_list = sorted({str(code) for code in codes if code})
    now = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
    conn = sqlite3.connect(immutable_db_path(), timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    try:
        with conn:
            conn.execute(
                "DELETE FROM auction_frozen WHERE trade_date = ? AND table_name = ?",
                (trade_date, table),
            )
            conn.executemany(
                "INSERT INTO auction_frozen (trade_date, table_name, ts_code, frozen_at) "
                "VALUES (?, ?, ?, ?)",
                [(trade_date, table, code, now) for code in code_list],
            )
            conn.execute(
                "INSERT INTO auction_freeze_meta "
                "(trade_date, table_name, frozen_at, row_count) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(trade_date, table_name) DO UPDATE SET "
                "frozen_at=excluded.frozen_at, row_count=excluded.row_count",
                (trade_date, table, now, len(code_list)),
            )
    finally:
        conn.close()
    invalidate_board_reads()
    return len(code_list)


@_read_cached
def _names_from_db() -> dict[str, str]:
    rows = _select("stock_basic", "ts_code, name", "name IS NOT NULL AND name != ''", ())
    return {str(row["ts_code"]): str(row["name"]) for row in rows}


@_scope_cached
def load_names(trade_date: str) -> dict[str, str]:
    """股票名称（Tushare stock_basic 盘前落库；降级 market_state.stock_names）。"""
    names = _names_from_db()
    if names:
        return names
    from ..market import state as market_state

    return dict(market_state.stock_names)


@_scope_cached
@_read_cached
def load_lu_desc() -> dict[str, str]:
    """异动原因（Tushare ``limit_list_ths`` 涨停池 → ``kpl_list`` 盘前落库）。

    读 ``stock_basic.lu_desc``；为空的行不返回，调用方回落 ``events.db.reason``。
    与 ``load_names`` 一样按 ts_code 索引（无内存降级源，整函数可跨轮次缓存）。
    """
    rows = _select(
        "stock_basic", "ts_code, lu_desc", "lu_desc IS NOT NULL AND lu_desc != ''", ()
    )
    return {str(row["ts_code"]): str(row["lu_desc"]) for row in rows}


@_scope_cached
@_read_cached(extra=_sector_engine_key)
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


@_scope_cached
@_read_cached(extra=_sector_engine_key)
def load_float_shares() -> dict[str, float]:
    """流通股本（股）。来源同 `load_float_mv`：Tushare `daily_basic.float_share`（万股）。"""
    from ..sector import state as sector_state

    engine = sector_state.sector_engine
    data = getattr(getattr(engine, "hist_cache", None), "data", None)
    if not isinstance(data, dict):
        return {}
    result: dict[str, float] = {}
    for ts_code, hist in data.items():
        share = _number(getattr(hist, "float_share", None))
        if share and share > 0:
            result[ts_code] = share * WAN_YUAN
    return result


def intraday_float_mv(
    base_mv: float | None, shares: float | None, price: float | None
) -> float | None:
    """当日流通市值（元）= 流通股本 × 最新价。

    `daily_basic` 是 EOD 数据，当日盘中拿不到（Tushare 要收盘后才发布），不现算就会
    拿上一交易日的市值充数；实测偏差 = −涨幅/(1+涨幅)（涨停股偏低 9.09%、20cm
    偏低 16.67%）。

    `base_mv` = 基准日（最近一个已发布日）的 circ_mv，作为**无股本/无现价时的回落值**。
    回落而不是留空：留空会让 capacity_mode 的 `>= 50亿` 筛选把标的整表剔除。
    """
    if shares and shares > 0 and price and price > 0:
        return shares * price
    return base_mv


# ── 流值兜底：HistCache 缺席的票按 ts_code 直查 ─────────────────────────────
#
# HistCache 的股票全集由窗口内 `daily` 反推，停牌跨过「近 5 日」窗口、复牌首日
# 的票会整只缺席（如 300773.SZ：20261008~20261016 停牌，20261019 复牌）。
# 此时按 ts_code 直查 `daily_basic` 最近一条即可补出流值。
#
# 边界：**只补 circ_mv / float_share**（可回溯的慢变量），不回溯 daily 的
# 涨跌幅/成交额序列（那是「近 N 日」语义，回溯会灌进陈旧涨幅）；也不回写
# HistCache —— 题材打分（D12 等）的行为完全不变。

_prev_float_memo: dict[tuple[str, str], tuple[float | None, float | None]] = {}
_prev_float_lock = threading.Lock()
_prev_float_client: Any = None
_prev_float_client_lock = threading.Lock()


def _get_tushare_client() -> Any:
    """惰性复用单个 Tushare 客户端（3s 超时：兜底失败不能拖慢看板）。"""
    global _prev_float_client
    with _prev_float_client_lock:
        if _prev_float_client is None:
            from ..sector.tushare_client import TushareClient, load_token

            _prev_float_client = TushareClient(load_token(), timeout=3.0)
        return _prev_float_client


def _query_prev_float(ts_code: str, day: str) -> tuple[float | None, float | None]:
    """`daily_basic` 最近一条有效值 → (流通市值 元, 流通股本 股)。

    失败（无 token / 网络 / 无数据）一律返回 (None, None)：兜底失败等价于没有兜底。
    """
    try:
        start = (datetime.strptime(day, "%Y%m%d") - timedelta(days=60)).strftime("%Y%m%d")
        rows = _get_tushare_client().fetch(
            "daily_basic",
            {"ts_code": ts_code, "start_date": start, "end_date": day},
            "ts_code,trade_date,circ_mv,float_share",
        )
    except Exception as exc:  # noqa: BLE001 - 兜底链路不得影响看板
        logger.warning("board: 兜底取 %s 流通市值失败（%s）", ts_code, exc)
        return (None, None)
    for row in sorted(rows, key=lambda r: str(r.get("trade_date") or ""), reverse=True):
        circ_mv = _number(row.get("circ_mv"))
        share = _number(row.get("float_share"))
        if (circ_mv and circ_mv > 0) or (share and share > 0):
            return (
                circ_mv * WAN_YUAN if circ_mv and circ_mv > 0 else None,
                share * WAN_YUAN if share and share > 0 else None,
            )
    return (None, None)


def load_prev_float(
    ts_code: str, day: str | None = None
) -> tuple[float | None, float | None]:
    """HistCache 无此票时的流值兜底，按 `(ts_code, 自然日)` 永久 memo。"""
    day = day or today()
    key = (ts_code, day)
    with _prev_float_lock:
        if key in _prev_float_memo:
            return _prev_float_memo[key]
    value = _query_prev_float(ts_code, day)
    with _prev_float_lock:
        _prev_float_memo[key] = value
    return value


def with_float_fallback(
    float_mv: dict[str, float],
    float_shares: dict[str, float],
    codes: Iterable[str],
) -> tuple[dict[str, float], dict[str, float]]:
    """给 HistCache 缺席的代码补 circ_mv / float_share（只服务看板「流值」列）。

    两个入参是 `_read_cached` 的共享对象（调用方只读），只在确实缺票时复制。
    """
    if os.getenv("BOARD_FLOAT_FALLBACK", "1") == "0":
        return float_mv, float_shares
    missing = [c for c in codes if c not in float_mv and c not in float_shares]
    if not missing:
        return float_mv, float_shares
    mv, shares = dict(float_mv), dict(float_shares)
    for ts_code in dict.fromkeys(missing):  # 去重保序：同表内可能出现重复代码
        base_mv, share = load_prev_float(ts_code)
        if base_mv:
            mv[ts_code] = base_mv
        if share:
            shares[ts_code] = share
    return mv, shares


@_scope_cached
@_read_cached(extra=_sector_engine_key)
def load_prev_amount() -> dict[str, float]:
    """昨交易日成交额（元）。

    来源：``HistCache.data[*].prev_amount``——Tushare ``daily.amount`` 原值，单位**千元**
    （不是万元），按 ``limit_date``（昨交易日）精确取；此处 ×1e3 换算为元。
    """
    from ..sector import state as sector_state

    engine = sector_state.sector_engine
    data = getattr(getattr(engine, "hist_cache", None), "data", None)
    if not isinstance(data, dict):
        return {}
    result: dict[str, float] = {}
    for ts_code, hist in data.items():
        amount = _number(getattr(hist, "prev_amount", None))
        if amount and amount > 0:
            result[ts_code] = amount * QIAN_YUAN
    return result


# ── 竞价快照（09:25） ─────────────────────────────────────────────────────────


@_read_cached
def _auction_from_db(trade_date: str) -> dict[str, dict[str, Any]]:
    rows = _select(
        "auction_limit",
        "ts_code, bid_p, upper_limit, open_price, time, pre_close, pct_chg, amount",
        "trade_date = ?",
        (trade_date,),
    )
    return {str(row["ts_code"]): dict(row) for row in rows}


@_scope_cached
def load_auction(trade_date: str) -> dict[str, dict[str, Any]]:
    """09:25 竞价快照。权威源：immutable.db.auction_limit；降级：内存竞价快照。"""
    rows = _auction_from_db(trade_date)
    if rows:
        return rows
    if trade_date != today():
        return {}
    from ..market import state as market_state

    return dict(getattr(market_state, "auction_snapshot", {}) or {})


def load_auction_open_limit(trade_date: str) -> frozenset[str]:
    """竞价涨停 ∧ 开盘即涨停的标的（盘中池排除集）。

    判据（严格版，见 ``docs/design/board/board-contract.md`` §6）：

    1. **竞价涨停**：09:25 买一价 ``bid_p >= upper_limit``（盘口有买单封在涨停）；
    2. **开盘涨停**：09:25 撮合价 ``open_price >= upper_limit``（撮合价即当日开盘价）。

    两条同时成立才排除：**竞价封住但开盘低于涨停、盘中再涨停的不算**——那是真正的
    盘中机会。:func:`load_auction` 自带「库空 → 内存竞价快照」降级，所以 09:30 落库
    前也能用；数据缺失（无行 / ``open_price`` NULL）一律**不排除**（fail-open，宁可多看）。

    只读 09:25 定稿快照，不受盘中炸板/回封影响（炸板、回封都不改这一行）。
    """
    excluded: set[str] = set()
    for ts_code, row in load_auction(trade_date).items():
        upper_limit = _number(row.get("upper_limit"))
        if upper_limit is None or upper_limit <= 0:
            continue
        bid_p = _number(row.get("bid_p"))
        open_price = _number(row.get("open_price"))
        if bid_p is not None and bid_p >= upper_limit and open_price is not None and open_price >= upper_limit:
            excluded.add(str(ts_code))
    return frozenset(excluded)


# ── 盘中来源（聚合层） ────────────────────────────────────────────────────────


@_scope_cached
def load_seal_status(trade_date: str) -> dict[str, dict[str, Any]]:
    """封板/触板状态。**当前会话（live/回放）以 tick 快照为准**；历史日期读 stock_status。

    当前会话不再依赖外部快照进程的封板状态机：``is_sealed / is_touched / seal_amount /
    upper_limit`` 由 ``TickSnapshotCache.update`` 每 tick 现算。``first_touch_time /
    first_seal_time / zhaban_count / seal_state`` 仍可能为空（状态机废弃后 board 不使用）。

    只返回“有触板/封板迹象”的标的，避免把全市场 5000 只塞进 ``collect()`` 的关注集。
    """
    current = trade_date == panels_trade_date()
    result: dict[str, dict[str, Any]] = {}
    if current:
        from ..market import state as market_state

        for ts, snap in market_state.tick_cache.get_all().items():
            if not (snap.is_touched or snap.is_sealed or snap.seal_state):
                continue
            result[ts] = {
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
    # 历史日期：stock_status 是唯一来源；当前会话用它补齐 tick 尚未覆盖的标的。
    for row in _select("stock_status", "*", "trade_date = ?", (trade_date,)):
        result.setdefault(str(row["ts_code"]), dict(row))
    return result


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


# ── 组级四价（契约 §3.2） ──────────────────────────────────────────────────────

# 四价字段名 → 价格字段名。收（收盘/最新）与行内「涨幅」列同一个价。
FOUR_PRICE_FIELDS: tuple[tuple[str, str], ...] = (
    ("open_pct", "open"),
    ("high_pct", "high"),
    ("low_pct", "low"),
    ("close_pct", "price"),
)


def mean_pct(samples: Iterable[tuple[Any, Any]]) -> float | None:
    """(价格, 昨收) 样本 → (价格 − 昨收) / 昨收 × 100 的等权均值（2 位小数）。

    逐样本先判有效性（昨收 > 0 且价格 > 0；0/负不是合法价，按缺失丢弃），
    无有效样本返回 None（前端 ``-``），**不用其它列推算**。
    """
    values: list[float] = []
    for price, prev_close in samples:
        value = _positive(price)
        base = _positive(prev_close)
        if value is None or base is None:
            continue
        values.append((value - base) / base * 100.0)
    return round(sum(values) / len(values), 2) if values else None


@_scope_cached
def load_limit_states(trade_date: str) -> dict[str, dict[str, float | None]]:
    """涨停价 / 封单金额（仅前端「隐藏涨停」过滤用，不是展示列）。

    口径（已确认）：``price >= upper_limit`` **且** ``seal_amount > 3000 万元``。

    载体切换：
    1. **当日**：内存 tick 快照 ``market_state.tick_cache``——``seal_amount`` 每 tick 重算
       （``bid_p1 × bid_v1``），是唯一「实时封单」来源；``stock_status`` 只在封板事件
       边沿写一次，封住后封单继续增长不会体现到库里。tick 值缺失时才回落库值。
    2. ``stock_status``：封板事件时点值，**历史日期的唯一来源**（当日内存无该票时也回落）。

    字段有效性：``upper_limit <= 0`` 按缺失处理（同价格口径）；``seal_amount`` **保留 0**
    （0 = 当前无封单），只有没有记录才是 ``None``。
    """
    # 复用 stock_status 的读取（``load_seal_status`` 已选整行，含这两列），不再二次查库。
    states: dict[str, dict[str, float | None]] = {
        ts_code: {
            "upper_limit": _positive(row.get("upper_limit")),
            "seal_amount": _number(row.get("seal_amount")),
        }
        for ts_code, row in load_seal_status(trade_date).items()
    }
    if trade_date != panels_trade_date():
        return states
    from ..market import state as market_state

    for ts_code, snap in market_state.tick_cache.get_all().items():
        current = states.get(ts_code) or {}
        upper_limit = _positive(snap.upper_limit)
        seal_amount = _number(snap.seal_amount)
        states[ts_code] = {
            "upper_limit": upper_limit if upper_limit is not None else current.get("upper_limit"),
            "seal_amount": seal_amount if seal_amount is not None else current.get("seal_amount"),
        }
    return states


@_scope_cached
def load_day_prices(trade_date: str) -> dict[str, dict[str, float | None]]:
    """当日 开/高/低/昨收（组级四价用）。载体按「同一语义、不同载体」整体切换：

    1. 当日（``trade_date == 今日``）：内存 tick 快照 ``market_state.tick_cache``
       —— 原始 tick 的 open/high/low/pre_close，每 tick 更新、全市场覆盖；
    2. ``immutable.db.stock_status``：封板/炸板/回封事件时点值（仅这些标的在表内），
       历史日期的唯一来源，也是当日内存里没有该标的时的回落来源。

    切换粒度是**按标的整体切换**（有内存记录就整份用内存，缺的字段即 None），
    与 ``_build_facts`` 的盘中来源切换一致，不逐字段拼两个载体。
    字段有效性：``<=0`` 视为缺失（0 不是合法价，快照/落库端的 0.0 代表「尚无成交」）。
    """
    prices: dict[str, dict[str, float | None]] = {}
    for row in _select("stock_status", "ts_code, open, high, low, pre_close", "trade_date = ?", (trade_date,)):
        prices[str(row["ts_code"])] = {
            "open": _positive(row["open"]),
            "high": _positive(row["high"]),
            "low": _positive(row["low"]),
            "pre_close": _positive(row["pre_close"]),
        }
    if trade_date == panels_trade_date():
        from ..market import state as market_state

        for ts_code, snap in market_state.tick_cache.get_all().items():
            prices[ts_code] = {
                "open": _positive(snap.open),
                "high": _positive(snap.high),
                "low": _positive(snap.low),
                "pre_close": _positive(snap.pre_close),
            }
    return prices


def group_metrics(
    ts_codes: Iterable[str],
    day_prices: dict[str, dict[str, float | None]],
    close_prices: dict[str, float | None],
) -> dict[str, Any]:
    """组级指标（契约 §3.2）：组内**可见标的**等权平均的四价相对昨收涨跌幅。

    ``ts_codes`` 传组内可见标的（同一标的只算一次）；``day_prices`` 见 ``load_day_prices``；
    ``close_prices`` 是「收」用的价（= 行内「涨幅」列同一个价）。
    四项逐列独立取有效样本，某项无样本即 None；情绪/仓位无口径，恒 None。
    """
    samples: dict[str, list[tuple[Any, Any]]] = {field: [] for _, field in FOUR_PRICE_FIELDS}
    for ts_code in dict.fromkeys(ts_codes):
        day = day_prices.get(ts_code) or {}
        prev_close = day.get("pre_close")
        for _, field in FOUR_PRICE_FIELDS:
            price = close_prices.get(ts_code) if field == "price" else day.get(field)
            samples[field].append((price, prev_close))
    return {
        key: mean_pct(samples[field]) for key, field in FOUR_PRICE_FIELDS
    } | {"emotion": None, "status": "监控中", "position": None}


# ── 题材 / 事件 ───────────────────────────────────────────────────────────────

# 手工补录：命中即覆盖 events.db.layer（题材窗口 topic_window 仍是第一优先）。
# 文件格式 ``ts_code,topic``，一行一只；用 mtime/size 作缓存键，改完文件即失效。
MANUAL_TOPICS_FILE = Path(
    os.getenv(
        "MANUAL_TOPICS_FILE",
        str(Path(__file__).resolve().parents[2] / "data" / "manual_topics.csv"),
    )
)


def _manual_topics_key() -> tuple[str, int, int]:
    try:
        st = MANUAL_TOPICS_FILE.stat()
        return (str(MANUAL_TOPICS_FILE), st.st_mtime_ns, st.st_size)
    except OSError:
        return (str(MANUAL_TOPICS_FILE), 0, 0)


@_read_cached(extra=_manual_topics_key)
def load_manual_topics() -> dict[str, list[str]]:
    """手工补录的概念（覆盖 events.db.layer）。返回 ``{ts_code: [topic]}``。"""
    try:
        with MANUAL_TOPICS_FILE.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
    except OSError:
        return {}
    result: dict[str, list[str]] = {}
    for index, row in enumerate(rows):
        ts_code = row[0].strip() if row else ""
        topic = row[1].strip() if len(row) > 1 else ""
        if index == 0 and ts_code.lower() == "ts_code":
            continue
        if not ts_code or not topic or ts_code in result:
            continue
        result[ts_code] = [topic]
    return result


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


# ── 事件库：整表读一次 + 进程内 TTL 缓存 ────────────────────────────────────────
# 为什么要缓存：``EVENTS_DB`` 在 NFS 上（``/nas``，hard 挂载）。按 code 列表查会退化成
# 「每个代码一次随机索引探测」，每次探测经 NFS 约 20ms——实测 ``IN(100)`` 3.6s、
# ``IN(1000)`` 27s，且重复调用同样慢（不是冷缓存）。而看板每拍要为一拍的全部标的
# 查 6 次（6 张表），推流节拍因此从设计的 0.5s 掉到 4~6s（app 进程 CPU 67%、
# iowait 12%）。改为「整表顺序读一次（实测 ~10s）+ 进程内缓存」后，每次调用只剩
# 内存查表。
#
# 缓存键含 ``(路径, mtime_ns, size)``：库被更新/替换时自动失效。TTL 只作为「最长
# 陈旧时间」的兜底（事件库按日/小时更新）。读整表是阻塞的——调用方在
# ``asyncio.to_thread``（看板广播）或线程池（同步端点）里，不会阻塞事件循环。
EVENTS_CACHE_TTL = float(os.getenv("BOARD_EVENTS_CACHE_TTL", "600"))

_events_cache: tuple[tuple[str, int, int], float, dict[str, list[dict[str, Any]]]] | None = None


def _events_db_key() -> tuple[str, int, int] | None:
    """事件库身份（路径 + mtime_ns + 大小）；不存在/不可访问返回 None。"""
    try:
        st = EVENTS_DB.stat()
    except OSError:
        return None
    return (str(EVENTS_DB), st.st_mtime_ns, st.st_size)


def _load_events_by_code() -> dict[str, list[dict[str, Any]]]:
    """整表读事件库 → ``{code: [行, ...]}``（组内按 calendar_day 降序）。

    过滤条件与旧查询一致：``main_id = primary_main_id OR main_id IS NULL``（只取主事件，
    排除从事件）。列缺失时按实际存在的列取（旧实现同款容错）。失败时返回上次缓存
    （没有则空），避免库不可用时每次调用都去撞 NFS。
    """
    global _events_cache
    now = time.monotonic()
    key = _events_db_key()
    if _events_cache is not None:
        cached_key, expires_at, data = _events_cache
        if key is not None and cached_key == key and now < expires_at:
            return data
    if key is None:  # 库不存在：缓存空结果，别每次调用都 stat+连库
        _events_cache = (("", 0, 0), now + EVENTS_CACHE_TTL, {})
        return {}

    try:
        conn = sqlite3.connect(EVENTS_DB)
        conn.row_factory = sqlite3.Row
        try:
            columns = {str(row[1]) for row in conn.execute("PRAGMA table_info(event_stocks)")}
            if "code" not in columns:
                _events_cache = (key, now + EVENTS_CACHE_TTL, {})
                return {}
            picked = [c for c in ("code", "topic_name", "calendar_day", "layer", "reason", "title") if c in columns]
            rows = conn.execute(
                f"SELECT {', '.join(picked)} FROM event_stocks "
                "WHERE main_id = primary_main_id OR main_id IS NULL"
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("board: 读取 events.db 失败: %s", exc)
        return _events_cache[2] if _events_cache else {}

    by_code: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        data = dict(row)
        ts_code = str(data.get("code") or "")
        if ts_code:
            by_code.setdefault(ts_code, []).append(data)
    for items in by_code.values():
        items.sort(key=lambda d: str(d.get("calendar_day") or ""), reverse=True)
    _events_cache = (key, now + EVENTS_CACHE_TTL, by_code)
    return by_code


def load_event_contexts(ts_codes: Iterable[str]) -> dict[str, dict[str, Any]]:
    """事件上下文（异动原因 / 新闻 / 概念降级源）。产出方：外部事件库 events.db。

    返回 ``{ts_code: {"topics": [...], "reason": str|None, "news": str|None}}``；
    只有事件库里存在行的代码才出现（哪怕三个字段都是空）。数据取自进程内缓存，
    见 `_load_events_by_code`。
    """
    codes = [code for code in dict.fromkeys(ts_codes) if code]
    if not codes:
        return {}
    by_code = _load_events_by_code()

    contexts: dict[str, dict[str, Any]] = {}
    for ts_code in codes:
        code_rows = by_code.get(ts_code)
        if not code_rows:
            continue
        context = contexts.setdefault(ts_code, {"topics": [], "reason": None, "news": None})
        for data in code_rows:  # 按 calendar_day 降序，先到即最新
            if context["reason"] and context["news"] and len(context["topics"]) >= 3:
                break  # 该标的字段已取满
            layer = normalize_topic(data.get("layer"))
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


@_scope_cached
def load_strategy_scores(trade_date: str) -> dict[str, dict[str, float | None]]:
    """Read score and seal probability from the active scoring chain.

    ``runtime_mode() == "runner"``（旧进程内链路已下线）：读新链路落库行，
    即 ``release_id`` 非空的行。``strategy_id`` 只是双跑期的命名空间
    （``limit_up_runner`` / ``limit_up``），不作为读取条件；同一代码若有多行，
    按 ``activation_seq`` 取最新一次激活的结果。

    ``in_process``（双跑/回退期）：仍读旧链路的 ``strategy_id='limit_up_v1'``，
    并显式排除带 ``release_id`` 的新链路行，避免两套口径混读。
    历史空 ``strategy_id`` 行不读。
    """
    if runtime_mode() == "runner":
        rows = _select(
            "strategy_score",
            "ts_code, score, seal_prob",
            "trade_date = ? AND release_id IS NOT NULL AND release_id != '' "
            "ORDER BY activation_seq DESC, updated_at DESC",
            (trade_date,),
        )
        out: dict[str, dict[str, float | None]] = {}
        for row in rows:
            code = str(row["ts_code"])
            if code in out:  # 已按 activation_seq 倒序，首行为最新
                continue
            out[code] = {
                "score": _number(row["score"]),
                "seal_prob": _number(row["seal_prob"]),
            }
        return out

    rows = _select(
        "strategy_score",
        "ts_code, score, seal_prob",
        "trade_date = ? AND strategy_id = ? AND COALESCE(release_id, '') = ''",
        (trade_date, STRATEGY_ID_LIMIT_UP_V1),
    )
    return {
        str(row["ts_code"]): {
            "score": _number(row["score"]),
            "seal_prob": _number(row["seal_prob"]),
        }
        for row in rows
    }


# ── 多模型打分产出（model_score_latest + 列配置，D13/D18/D26）────────────


@_scope_cached
def load_model_columns() -> list[dict]:
    """enabled 模型列（§5.5）：按 display_order 排序；空表时代码默认兑底。"""
    rows = _select(
        "board_model_column",
        "column_key, model_id, output_name, label, display_order, format, unit, sortable",
        "enabled = 1 ORDER BY display_order, column_key",
        (),
    )
    if rows:
        return [
            {
                "key": str(row["column_key"]),
                "label": str(row["label"]),
                "model_id": str(row["model_id"]),
                "output_name": str(row["output_name"]),
                "display_order": int(row["display_order"]),
                "format": row["format"],
                "unit": row["unit"],
                "sortable": bool(row["sortable"]),
                "base": False,
            }
            for row in rows
        ]
    from ..scoring import multi_contracts

    return [
        {
            "key": row["column_key"], "label": row["label"],
            "model_id": row["model_id"], "output_name": row["output_name"],
            "display_order": row["display_order"], "format": row["format"],
            "unit": row["unit"], "sortable": bool(row["sortable"]), "base": False,
        }
        for row in multi_contracts.DEFAULT_BOARD_COLUMN_ROWS
    ]


@_scope_cached
def load_admission_output() -> str | None:
    """准入门槛字段（D19）：registry 里唯一非空 admission_output（enabled 模型）。"""
    rows = _select(
        "model_registry",
        "admission_output",
        "admission_output IS NOT NULL AND admission_output != '' AND enabled = 1",
        (),
    )
    for row in rows:
        value = str(row["admission_output"])
        if value:
            return value
    return None


@_scope_cached
def load_model_scores(
    trade_date: str, include_disabled: bool = False
) -> dict[str, dict[str, float | None]]:
    """``{ts_code: {column_key: value}}`；默认只含 enabled 列（D26），缺失列不出键。

    ``include_disabled=True``：不限 enabled（历史视图用）——旧交易日只有已下线的
    模型（v1/v2/live_clf）出过分，只认 enabled 列会把整列取成空（见
    ``resolve_seal_prob_column`` 的兜底链）。
    """
    enabled = (
        None if include_disabled else {column["key"] for column in load_model_columns()}
    )
    rows = _select(
        "model_score_latest",
        "ts_code, model_id, output_name, value",
        "trade_date = ?",
        (trade_date,),
    )
    out: dict[str, dict[str, float | None]] = {}
    for row in rows:
        key = f"{row['model_id']}.{row['output_name']}"
        if enabled is not None and key not in enabled:
            continue
        code = str(row["ts_code"])
        values = out.setdefault(code, {})
        if key not in values:  # 同键多行时首行最新（无排序保证时保守取首）
            values[key] = _number(row["value"])
    return out


#: score 的 ``input_ts`` 与 board 当前 tick 允许的最大超前（毫秒市场时间）。
#: 快回放时 Runner 读到的因子行可能领先 Python tick 消费端；超过该值视为“未来分数”，
#: board 不显示、也不用于分数驱动入池。
SCORE_TS_TOLERANCE_MS = int(os.getenv("BOARD_SCORE_TS_TOLERANCE_MS", "5000"))


@_scope_cached
def load_model_score_ts(trade_date: str) -> dict[str, dict[str, float | None]]:
    """``{ts_code: {column_key: input_ts}}``：模型分数的行情时刻（epoch 秒）。

    Runner 侧已把 ``input_ts`` 改为因子行的 ``ts_event``（市场时间）；老数据/无因子时间
    的行可能为 0 或墙钟，调用方用 :func:`score_ts_sod_ns` 判定“无法对齐”后跳过过滤。
    """
    rows = _select(
        "model_score_latest",
        "ts_code, model_id, output_name, input_ts",
        "trade_date = ?",
        (trade_date,),
    )
    out: dict[str, dict[str, float | None]] = {}
    for row in rows:
        key = f"{row['model_id']}.{row['output_name']}"
        code = str(row["ts_code"])
        values = out.setdefault(code, {})
        if key not in values:  # 同键多行时首行最新（与 load_model_scores 一致）
            values[key] = _number(row["input_ts"])
    return out


def score_ts_sod_ns(input_ts: float | None, trade_date: str) -> int | None:
    """分数 ``input_ts``（epoch 秒）→ 当日纳秒；无法对齐返回 None。

    无法对齐的三种情况（调用方应跳过过滤，保持旧行为）：
    - ``input_ts`` 为空/0/非数；
    - 时间戳落在 **别的日期**（老数据的墙钟时间、跨日回放）；
    - 不在交易时段附近（防止把墙钟 13:31 当成市场时间）。
    """
    try:
        ts = float(input_ts)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if ts <= 0:
        return None
    if ts > 1e12:  # 兼容误存成毫秒的调用方
        ts /= 1000.0
    try:
        dt = datetime.fromtimestamp(ts, ZoneInfo("Asia/Shanghai"))
    except (OverflowError, OSError, ValueError):
        return None
    if dt.strftime("%Y%m%d") != str(trade_date):
        return None
    secs = dt.hour * 3600 + dt.minute * 60 + dt.second
    if secs < 9 * 3600 or secs > 15 * 3600 + 30 * 60:
        return None
    return (secs * 1000 + dt.microsecond // 1000) * 1_000_000


def score_is_ahead(
    input_ts: float | None,
    board_tick_ns: int | None,
    trade_date: str,
    tolerance_ms: int | None = None,
) -> bool:
    """分数是否**超前** board 当前 tick（快回放时 Runner 跑在行情消费端前面）。

    ``board_tick_ns <= 0`` / 分数时间无法对齐 → False（不做过滤）。
    """
    if not board_tick_ns or board_tick_ns <= 0:
        return False
    score_ns = score_ts_sod_ns(input_ts, trade_date)
    if score_ns is None:
        return False
    tolerance = SCORE_TS_TOLERANCE_MS if tolerance_ms is None else tolerance_ms
    return score_ns > board_tick_ns + tolerance * 1_000_000


# 封板概率兜底链（历史视图专用，2026-12-02）：当前准入模型（limit_up_v3）只从
# 20261201 起才有分；旧交易日是 v2 / live_clf / v1 出的。按“新→旧”取当日**实际有分**
# 的第一列，并把列名标注成实际模型，避免把 v2 的分当成 v3 看。
SEAL_PROB_FALLBACKS: tuple[tuple[str, str], ...] = (
    ("limit_up_v2.seal_prob", "封板概率(v2)"),
    ("live_clf.seal_prob", "封板概率(live_clf)"),
    ("limit_up_v1.seal_prob", "封板概率(v1)"),
)
# 旧进程内链路（strategy_score）：与 v1 同源。
STRATEGY_SEAL_PROB = "strategy_score.seal_prob"


@_read_cached
def load_model_keys(trade_date: str) -> frozenset[str]:
    """当日 ``model_score_latest`` 实际有的列键（不看 enabled），用于兜底选列。"""
    rows = _select(
        "model_score_latest", "model_id, output_name", "trade_date = ?", (trade_date,)
    )
    return frozenset(f"{row['model_id']}.{row['output_name']}" for row in rows)


@_scope_cached
def resolve_seal_prob_column(
    trade_date: str, any_model: bool = False
) -> tuple[str | None, str | None]:
    """封板概率取值列：``(column_key, 列名覆盖)``，列名覆盖 None = 用默认列名。

    - ``any_model=False``（实时/今天）：只看准入列，行为与以前完全一致；
    - ``any_model=True``（历史视图）：准入列当日无分时，按 ``SEAL_PROB_FALLBACKS``
      取当日实际有分的新→旧模型，最后回落旧链路 ``strategy_score``。
      用了非准入列 → 同时返回带模型后缀的列名。
    """
    admission = load_admission_output()
    if not any_model:
        return admission, None
    keys = load_model_keys(trade_date)
    if admission and admission in keys:
        return admission, None
    for key, label in SEAL_PROB_FALLBACKS:
        if key in keys:
            return key, label
    if load_strategy_scores(trade_date):
        return STRATEGY_SEAL_PROB, "封板概率(v1)"
    return admission, None


def close_block_signature(trade_date: str) -> tuple[str, str]:
    """``model_score_close`` 的轻量变化签名：``(行数, 最新 updated_at)``。

    盘后终值由独立进程 ``close_main`` 直写 immutable.db，不 bump 看板代次；
    广播（``broadcast``）在「快照代次不变」时用这个签名探测终值表是否变了，
    变了才强制重建一帧。表为空/无该日数据时返回 ``("0", "")``。

    不走 ``@_read_cached``：签名必须实时反映「跨进程刚写入」的行；调用方
    （broadcast）自己按 30s 节流，本函数只做一次轻量 ``COUNT/MAX``。
    """
    rows = _select(
        "model_score_close",
        "COUNT(*) AS n, MAX(updated_at) AS t",
        "trade_date = ?",
        (trade_date,),
    )
    if not rows:
        return ("0", "")
    row = rows[0]
    n = row["n"]
    if n is None or int(n) == 0:
        return ("0", "")
    return (str(int(n)), str(row["t"] or ""))


@_read_cached
def load_model_close_block(trade_date: str) -> dict[str, Any]:
    """盘后日终终值表整块（``model_score_close``）：看板帧附带、前端弹窗原样展示。

    与 :func:`load_model_scores` 的区别：这里读的是**表数据本身**——不过滤 enabled
    列、不做准入门槛，供复盘时核对“终值表到底写了什么”。空表返回 ``{}``，
    前端据此隐藏入口。

    ``_read_cached``：close 表一天只变 1~2 次（15:05 / 15:40 coverage 轮），
    没必要让 2Hz 的看板帧每轮都多查一次库。
    """
    rows = _select(
        "model_score_close",
        "ts_code, model_id, output_name, value, task_id, updated_at",
        "trade_date = ?",
        (trade_date,),
    )
    if not rows:
        return {}

    # 列名/格式复用看板列配置（同一输出已经配过 label/format）；未配置的按 key 兜底。
    configured = {column["key"]: column for column in load_model_columns()}
    outputs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        key = f"{row['model_id']}.{row['output_name']}"
        if key in seen:
            continue
        seen.add(key)
        column = configured.get(key)
        if column is None:
            continue  # 未配置列的模型输出不进 outputs（与主页面口径一致，隐藏未配置列）
        order = column.get("display_order")
        outputs.append(
            {
                "key": key,
                "model_id": str(row["model_id"]),
                "output_name": str(row["output_name"]),
                "label": column.get("label") or key,
                "format": column.get("format"),
                "display_order": int(order) if order is not None else 10**6,
            }
        )
    outputs.sort(key=lambda item: (item["display_order"], item["key"]))

    names = load_names(trade_date)
    values: dict[str, dict[str, float | None]] = {}
    for row in rows:
        key = f"{row['model_id']}.{row['output_name']}"
        values.setdefault(str(row["ts_code"]), {})[key] = _number(row["value"])

    # 同一交易日可能被 15:05 主跑 / 15:40 coverage 轮两度覆盖：取 updated_at 最新的那行，
    # 让 task_id 与 updated_at 指向同一次写入（避免“时间对、任务号是上一轮”）。
    latest = max(rows, key=lambda row: str(row["updated_at"] or ""))
    return {
        "rows": len(rows),
        "trade_date": trade_date,
        "task_id": latest["task_id"],
        "updated_at": latest["updated_at"],
        "outputs": outputs,
        "data": [
            {"ts_code": code, "name": names.get(code), "values": values[code]}
            for code in sorted(values)
        ],
    }


# ── 汇总 ──────────────────────────────────────────────────────────────────────


def rank_topics_by_reason(topics: list[str], reason: str | None) -> list[str]:
    """按 events.reason 把命中的兜底概念排到前面（稳定排序，不增删概念）。

    同花顺板块归属较宽（如 PCB 厂也会挂“商业航天”），而 events.reason 是当日
    更贴近的题材描述。只在兜底来源上做重排，KPL/手工补录保持原顺序。
    """
    text = str(reason or "").strip()
    if not text or not topics:
        return topics
    tokens = [t for t in re.split(r"[+/、,，;；:：\s]+", text) if len(t) >= 2]

    def hit(name: str) -> bool:
        base = name.replace("概念", "").replace("板块", "").replace("精选", "").strip()
        return bool(base) and (
            name in text or base in text or any(token in name for token in tokens)
        )

    return sorted(topics, key=lambda name: 0 if hit(name) else 1)


def collect(trade_date: str) -> list[BoardFacts]:
    """汇总当日全部看板事实（关注集合内，逐列取数）。"""
    live = trade_date == panels_trade_date()
    prev_limit = load_prev_limit(trade_date)
    limit_state = load_limit_state(trade_date)
    names = load_names(trade_date)
    lu_desc = load_lu_desc()
    auction = load_auction(trade_date)
    status = load_seal_status(trade_date)
    day = load_day_prices(trade_date)
    snapshot = load_market_snapshot() if live else {}
    float_mv = load_float_mv()
    scores = load_strategy_scores(trade_date)

    watch: set[str] = set(prev_limit) | set(auction) | set(status)
    watch |= set(scores)  # load_strategy_scores 返回 {ts_code: {...}}（值为 dict，不是二元组）
    # 注意：**不再**把 `load_model_scores` 的标的并入关注集。
    # 模型对全市场出分（出分范围 ≠ 展示范围），若并入，看板会把 5000+ 只
    # 全部建 BoardFacts（含事件/题材查询），帧体积与耗时都翻十几倍。
    for ts, snap in snapshot.items():
        upper = _number(snap.get("upper_limit")) or 0.0
        price = _number(snap.get("price")) or 0.0
        if snap.get("is_sealed") or snap.get("seal_state") or (upper > 0 and price >= upper):
            watch.add(ts)

    events = load_event_contexts(watch)
    manual_topics = load_manual_topics()
    # 同花顺兜底是「当前」板块归属，历史日期不适用（避免把今天的题材贴到旧帧上）。
    fallback_topics = load_fallback_topics(watch) if live else {}
    facts: list[BoardFacts] = []
    for ts_code in sorted(watch):
        if not ts_code:
            continue
        facts.append(
            _build_facts(
                ts_code,
                prev_limit,
                limit_state,
                names,
                lu_desc,
                auction,
                status,
                day,
                snapshot,
                float_mv,
                scores,
                events,
                manual_topics,
                fallback_topics,
            )
        )
    return facts


def _build_facts(
    ts_code: str,
    prev_limit: dict[str, dict[str, Any]],
    limit_state: dict[str, int | None],
    names: dict[str, str],
    lu_desc: dict[str, str],
    auction: dict[str, dict[str, Any]],
    status: dict[str, dict[str, Any]],
    day_prices: dict[str, dict[str, float | None]],
    snapshot: dict[str, dict[str, Any]],
    float_mv: dict[str, float],
    scores: dict[str, dict[str, float | None]],
    events: dict[str, dict[str, Any]],
    manual_topics: dict[str, list[str]] | None = None,
    fallback_topics: dict[str, list[str]] | None = None,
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
        """当日开/高/低价：取 ``load_day_prices``（当日内存 tick 快照优先→ stock_status 回落）。

        非正价格不是合法价，按缺失处理（§3.1）；不在该表/无内存记录的标的三项均为 None。
        """
        return _positive((day_prices.get(ts_code) or {}).get(key))

    reason = lu_desc.get(ts_code) or event.get("reason")
    topics = (
        load_topics(ts_code)
        or (manual_topics or {}).get(ts_code, [])
        or list(event.get("topics") or [])
    )
    if not topics:
        topics = rank_topics_by_reason((fallback_topics or {}).get(ts_code, []), reason)[:3]

    return BoardFacts(
        ts_code=ts_code,
        code=ts_code.split(".")[0],
        name=names.get(ts_code) or str(prev.get("name") or "") or ts_code.split(".")[0],
        prev_limit_times=_int(prev.get("limit_times")),
        prev_limit_up=limit_state.get(ts_code),
        prev_limit_type=str(prev.get("limit_type") or ""),
        prev_close=_first(snap.get("pre_close"), (day_prices.get(ts_code) or {}).get("pre_close"), seal.get("pre_close"), prev.get("close")),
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
        topics=topics,
        reason=reason,
        news=event.get("news"),
        strategy_scores=dict(scores.get(ts_code) or {}),
    )
