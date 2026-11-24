"""昨日池今日：D-1 六张快照表的池子 × D 日最新价 / D-1 收盘价。

口径（产品已确认）：

- 池子：6 张 `*_snapshot` 表在 D-1 的**全量** `ts_code`（只增不删，收盘即最终集合）；
- 收益：`(D 最新价 − D-1 收盘价) / D-1 收盘价`；
  - live：`tick.price / tick.pre_close`（`pre_close` 即 D-1 收盘，交易所口径）；
  - 历史/回放：读 D-1 行上的三列；
- 存储：写在 **D-1 行**，3 列：
  - ``"close"``：D-1 收盘价（live 取 tick.pre_close；回退取 kline_bar D-1 最后一根 close）
  - ``next_day_price``：D 最新价（live 每分钟写；回退取 kline_bar D 最后一根 close）
  - ``next_day_updated_at``：该价格的时间（`YYYY-MM-DD HH:MM:SS`）
- live：`close` 从 09:15 首个 tick 写一次；`next_day_price` 从 **09:25** 起每分钟写；
- 回放：与 live 同一口径——``tick_cache`` 的时间就是回放时钟，同样按分钟把 `close` /
  `next_day_price` 写到 D-1 行（被回放过的历史日因此被补齐）；
- 历史：读最后落库值；整表没有任何 `next_day_price` 时，允许按 kline_bar 回算
  （``PREV_POOL_KL_FALLBACK``，默认开；不复权口径）；
- 停牌/无 tick：剔除出均值；无有效样本 → ``None``（前端显示 ``-``）。

本模块只服务看板 6 张策略表（不含 ``user_strategy`` / ``news_supplement``）。
"""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from . import sources

logger = logging.getLogger(__name__)

# 只处理这 6 张策略表（表 id = 前端 table id；库表名 = id + "_snapshot"）。
TABLES: tuple[str, ...] = (
    "first_board_auction",
    "first_board_intraday",
    "consecutive_auction",
    "consecutive_intraday",
    "tipping_mode",
    "capacity_mode",
)
_TABLE_SET = frozenset(TABLES)

# 09:25 撮合价起显示/写 next_day_price；09:15 起可写 close。
_AUCTION_START = "09:15:00"
_PRICE_START = "09:25:00"

_CACHE_TTL_S = 60.0
# 历史日期不会再变：缓存 1 小时，避免回放每 60s 重算一次 kline 回退。
_HIST_TTL_STATIC = 3600.0
_CACHE_MAX = 8

_lock = threading.RLock()
_prev_cache: dict[str, str] = {}
_pool_cache: dict[tuple[str, str], tuple[str, ...]] = {}
_hist_cache: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}
# (trade_date, ts_code) → (close, bar_time)：kline 最后一根 bar 的缓存（历史日静态）。
_bars_cache: dict[tuple[str, str], tuple[float, str]] = {}
# trade_date → {ts_code: (close, pre_close)}（Tushare daily，历史回退用）
_daily_cache: dict[str, tuple[float, dict[str, tuple[float, float]]]] = {}
_last_persist: dict[tuple[str, str], str] = {}
_live_latest: dict[tuple[str, str], dict[str, Any] | None] = {}
_last_live_date = ""
_last_replay_date = ""


def _now() -> datetime:
    return datetime.now(ZoneInfo("Asia/Shanghai"))


def _today() -> str:
    return _now().strftime("%Y%m%d")


def _fallback_enabled() -> bool:
    return os.getenv("PREV_POOL_KL_FALLBACK", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def _daily_enabled() -> bool:
    return os.getenv("PREV_POOL_DAILY_FALLBACK", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


# 库存值最低覆盖率：低于该比例视为残缺样本（如 live 只吃到尾部 tick 时写过 12/88），
# 不拿它算均值，整表交给 kline 回退。设 0 可关闭该保护。
MIN_STORED_COVERAGE = 0.8


def _connect() -> sqlite3.Connection:
    return sqlite3.connect(sources.immutable_db_path(), timeout=30)


def _hms(value: str | None) -> str:
    """``HH:MM:SS.mmm`` → ``HH:MM:SS``；空/异常返回空串。"""
    return (value or "")[:8]


def _iso(date: str, hms: str) -> str:
    """``YYYYMMDD`` + ``HH:MM:SS`` → ``YYYY-MM-DD HH:MM:SS``。"""
    if not hms:
        return ""
    text = date
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return f"{text} {hms}"


def prev_trade_date(trade_date: str) -> str:
    """D-1 交易日（进程内缓存）；Tushare 日历优先，失败回退本地 kline_bar。"""
    with _lock:
        cached = _prev_cache.get(trade_date)
    if cached is not None:
        return cached

    prev = ""
    try:
        from ..market.context import prev_trade_date as resolve

        prev = resolve(trade_date) or ""
    except Exception as exc:  # noqa: BLE001 - 日历失败时回退本地
        logger.warning("prev_pool: 解析 %s 的上一交易日失败 (%s)", trade_date, exc)

    if not prev:
        try:
            with _connect() as conn:
                row = conn.execute(
                    "SELECT MAX(trade_date) FROM kline_bar "
                    "WHERE timeframe = '1min' AND trade_date < ?",
                    (trade_date,),
                ).fetchone()
            prev = str(row[0]) if row and row[0] else ""
        except sqlite3.Error:
            prev = ""

    with _lock:
        if len(_prev_cache) >= _CACHE_MAX:
            _prev_cache.pop(next(iter(_prev_cache)), None)
        _prev_cache[trade_date] = prev
    return prev


def pool_codes(table_id: str, prev_date: str) -> tuple[str, ...]:
    """D-1 该表的全部池子代码（缓存）。"""
    if table_id not in _TABLE_SET or not prev_date:
        return ()
    key = (table_id, prev_date)
    with _lock:
        cached = _pool_cache.get(key)
    if cached is not None:
        return cached
    codes: tuple[str, ...] = ()
    try:
        with _connect() as conn:
            rows = conn.execute(
                f'SELECT ts_code FROM "{table_id}_snapshot" WHERE trade_date = ?',
                (prev_date,),
            ).fetchall()
        codes = tuple(str(row[0]) for row in rows if row[0])
    except sqlite3.Error as exc:
        logger.warning("prev_pool: 读取 %s 的池子失败 (%s)", table_id, exc)
    with _lock:
        if len(_pool_cache) >= _CACHE_MAX * len(TABLES):
            _pool_cache.clear()
        _pool_cache[key] = codes
    return codes


def _mode() -> str:
    """当前行情模式：``live`` / ``replay``（无信号链路时按 live）。"""
    from .. import state as app_state

    sig = getattr(app_state, "signal_ingest", None)
    return getattr(sig, "mode", "") or "live"


def _is_replay() -> bool:
    return _mode() == "replay"


def _is_live(trade_date: str) -> bool:
    """live：signal_ingest 非 replay，且看板日期就是日历今天。"""
    if _is_replay():
        return False
    return trade_date == _today()


def _replay_date() -> str:
    """回放交易日（与 `sources.panels_trade_date()` / 快照落库日期一致）。"""
    from .. import state as app_state

    sig = getattr(app_state, "signal_ingest", None)
    return str(getattr(sig, "date", "") or "") or sources.panels_trade_date()


def _session_date() -> str:
    """当前会话交易日：回放取回放日，实盘取日历今天。"""
    return _replay_date() if _is_replay() else _today()


def _in_session(trade_date: str) -> bool:
    """该日期是否就是当前会话日——只有会话日才用 tick 口径算并落库。

    live 会话日=日历今天，回放会话日=回放日；其它历史日只读落库值。
    """
    if _is_live(trade_date):
        return True
    return _is_replay() and trade_date == _replay_date()


def _replay_clock_ok() -> bool:
    """回放 09:25 前不显示（与 live 口径一致）。"""
    if not _is_replay():
        return True
    from ..market import state as market_state

    return _hms(getattr(market_state.tick_cache, "latest_tick_time", "")) >= _PRICE_START


def _guard_live_date(trade_date: str) -> bool:
    """live 跨日守卫：日期变化时重置 tick_cache + WARNING，本次返回 False。

    注意：live 数据源本身仍按启动日固定（``MdbxQuoteSource``），本守卫只防
    ``prev_pool`` 用陈旧 tick 写错值；live 跨日仍需按运维约定重启服务。
    """
    global _last_live_date

    today = _today()
    if trade_date != today:
        return False
    with _lock:
        previous = _last_live_date
        _last_live_date = today
    if previous and previous != today:
        logger.warning(
            "prev_pool: live 跨日（%s → %s），重置 tick_cache；请按运维约定重启 live 服务",
            previous,
            today,
        )
        try:
            from ..market import state as market_state

            market_state.tick_cache.reset()
        except Exception:  # noqa: BLE001
            logger.warning("prev_pool: tick_cache 重置失败")
        return False
    return True


def _reset_session_caches() -> None:
    """会话切换（回放日变化）时清进程内缓存，避免把上一天的价格写进错误的表。"""
    with _lock:
        _pool_cache.clear()
        _live_latest.clear()
        _last_persist.clear()
        _hist_cache.clear()


def _guard_replay_date(trade_date: str) -> bool:
    """回放跨日守卫：回放日变化时清缓存（tick_cache 由回放端自己重置）。"""
    global _last_replay_date

    with _lock:
        previous = _last_replay_date
        _last_replay_date = trade_date
    if previous and previous != trade_date:
        logger.info(
            "prev_pool: 回放日切换（%s → %s），清空池子/落库节流缓存", previous, trade_date
        )
        _reset_session_caches()
    return True


def _persist_minute(
    trade_date: str,
    prev_date: str,
    table_id: str,
    closes: dict[str, float],
    prices: dict[str, float],
    times: dict[str, str],
    latest: str,
) -> None:
    """每分钟一次：写 close + next_day_price / next_day_updated_at（best-effort）。"""
    if not closes and not prices:
        return
    key = (table_id, prev_date)
    minute = (max(times.values()) if times else latest)[:5]
    if not minute:
        return
    with _lock:
        if _last_persist.get(key) == minute:
            return
        _last_persist[key] = minute

    table = f"{table_id}_snapshot"
    close_rows = [
        (value, prev_date, code) for code, value in closes.items() if value > 0
    ]
    price_rows = [
        (prices[code], _iso(trade_date, _hms(times.get(code, ""))), prev_date, code)
        for code in prices
        if prices[code] > 0
    ]
    try:
        with _connect() as conn:
            if close_rows:
                conn.executemany(
                    f'UPDATE "{table}" SET "close" = COALESCE(NULLIF("close", 0), ?) '
                    "WHERE trade_date = ? AND ts_code = ?",
                    close_rows,
                )
            if price_rows:
                conn.executemany(
                    f'UPDATE "{table}" SET next_day_price = ?, next_day_updated_at = ? '
                    "WHERE trade_date = ? AND ts_code = ?",
                    price_rows,
                )
            conn.commit()
    except sqlite3.Error as exc:
        logger.warning(
            "prev_pool: 落库失败 table=%s date=%s minute=%s (%s)",
            table_id,
            prev_date,
            minute,
            exc,
        )


def _live_metrics(trade_date: str, table_id: str) -> dict[str, Any] | None:
    """从 tick_cache 实时算；09:15 写 close，09:25 起写/算 next_day_price。

    live 与回放同一口径：回放时 ``tick_cache`` 的时间就是回放时钟，同样把
    ``close`` / ``next_day_price`` 按分钟写到 D-1 行，回放过的历史日因此被补齐。
    """
    if _is_replay():
        if not _guard_replay_date(trade_date):
            return None
    elif not _guard_live_date(trade_date):
        return None

    from ..market import state as market_state

    cache = market_state.tick_cache
    latest = _hms(getattr(cache, "latest_tick_time", ""))
    if latest < _AUCTION_START:
        return None

    prev_date = prev_trade_date(trade_date)
    codes = pool_codes(table_id, prev_date)
    if not codes:
        return None

    closes: dict[str, float] = {}
    prices: dict[str, float] = {}
    times: dict[str, str] = {}
    values: list[float] = []
    for code in codes:
        snap = cache.get(code) if hasattr(cache, "get") else None
        if snap is None:
            continue
        pre_close = float(getattr(snap, "pre_close", 0.0) or 0.0)
        price = float(getattr(snap, "price", 0.0) or 0.0)
        tick_time = _hms(getattr(snap, "time", ""))
        if pre_close <= 0:
            continue
        if tick_time >= _AUCTION_START:
            closes[code] = pre_close
        if tick_time >= _PRICE_START and price > 0:
            prices[code] = price
            times[code] = tick_time
            values.append((price - pre_close) / pre_close * 100.0)

    _persist_minute(trade_date, prev_date, table_id, closes, prices, times, latest)
    if not values:
        return None
    last_time = max(times.values(), default=latest)
    return {
        "avg_pct": round(sum(values) / len(values), 2),
        "updated_at": _iso(trade_date, last_time),
        "source": "live",
    }


def _stored_metrics(prev_date: str, table_id: str) -> dict[str, Any] | None:
    """读 D-1 行上的三列；只要有任意一行写了 next_day_price，就只用库存值。"""
    try:
        with _connect() as conn:
            rows = conn.execute(
                f'SELECT "close", next_day_price, next_day_updated_at '
                f'FROM "{table_id}_snapshot" WHERE trade_date = ?',
                (prev_date,),
            ).fetchall()
    except sqlite3.Error as exc:
        logger.warning("prev_pool: 读取 %s 历史值失败 (%s)", table_id, exc)
        return None
    if not rows:
        return None

    has_stored = any(row[1] is not None for row in rows)
    if not has_stored:
        return None  # 交给 kline 回退

    values: list[float] = []
    last = ""
    for close, price, updated in rows:
        try:
            close_v = float(close) if close is not None else 0.0
            price_v = float(price) if price is not None else 0.0
        except (TypeError, ValueError):
            continue
        if close_v > 0 and price_v > 0:
            values.append((price_v - close_v) / close_v * 100.0)
        if updated and str(updated) > last:
            last = str(updated)
    n_pool = len(rows)
    if n_pool and len(values) / n_pool < MIN_STORED_COVERAGE:
        logger.info(
            "prev_pool: %s 库存值覆盖率 %d/%d 低于 %.2f，改用 kline 回退",
            table_id,
            len(values),
            n_pool,
            MIN_STORED_COVERAGE,
        )
        return None
    return {
        "avg_pct": round(sum(values) / len(values), 2) if values else None,
        "updated_at": last or None,
        "source": "stored",
    }


def _last_bars(trade_date: str, codes: tuple[str, ...]) -> dict[str, tuple[float, str]]:
    """每只股票当天最后一根 1min bar 的 (close, bar_time)。

    用 ``_bars_cache`` 按 ``(trade_date, ts_code)`` 缓存；缺失的代码一次 SQL 取全部 bar
    再在 Python 里取 max，避免 kline 大表 join/窗口排序。
    """
    if not codes:
        return {}
    with _lock:
        cached = {c: _bars_cache[(trade_date, c)] for c in codes if (trade_date, c) in _bars_cache}
    missing = [c for c in codes if (trade_date, c) not in cached]
    if missing:
        placeholders = ",".join("?" for _ in missing)
        try:
            with _connect() as conn:
                rows = conn.execute(
                    f"SELECT ts_code, bar_time, close FROM kline_bar "
                    f"WHERE trade_date = ? AND timeframe = '1min' "
                    f"AND ts_code IN ({placeholders})",
                    (trade_date, *missing),
                ).fetchall()
        except sqlite3.Error as exc:
            logger.warning("prev_pool: 读取 %s kline 失败 (%s)", trade_date, exc)
            rows = []
        fresh: dict[str, tuple[float, str]] = {}
        for code, bar_time, close in rows:
            try:
                value = (float(close), str(bar_time))
            except (TypeError, ValueError):
                continue
            key = str(code)
            current = fresh.get(key)
            if current is None or value[1] > current[1]:
                fresh[key] = value
        with _lock:
            for code, value in fresh.items():
                _bars_cache[(trade_date, code)] = value
        cached.update(fresh)
    return cached


def _daily_map(trade_date: str) -> dict[str, tuple[float, float]]:
    """Tushare ``daily`` 的 {ts_code: (close, pre_close)}（历史缓存 1h，今日 60s）。"""
    now = time.monotonic()
    with _lock:
        cached = _daily_cache.get(trade_date)
        if cached and now < cached[0]:
            return cached[1]
    data: dict[str, tuple[float, float]] = {}
    try:
        from ..market.tushare_remote import fetch_daily_close

        for row in fetch_daily_close(trade_date):
            code = str(row.get("ts_code") or "")
            try:
                close = float(row.get("close"))
                pre = float(row.get("pre_close"))
            except (TypeError, ValueError):
                continue
            if code and close > 0 and pre > 0:
                data[code] = (close, pre)
    except Exception as exc:  # noqa: BLE001 - 网络失败交给 kline 回退
        logger.warning("prev_pool: 读取 %s daily 失败 (%s)", trade_date, exc)
    ttl = _CACHE_TTL_S if trade_date == _today() else _HIST_TTL_STATIC
    with _lock:
        if len(_daily_cache) >= _CACHE_MAX * 2:
            _daily_cache.clear()
        _daily_cache[trade_date] = (now + ttl, data)
    return data


def _daily_metrics(trade_date: str, table_id: str, prev_date: str) -> dict[str, Any] | None:
    """回退：Tushare ``daily`` 的 close/pre_close（与 live 的 pre_close 同口径）。"""
    if not _daily_enabled():
        return None
    data = _daily_map(trade_date)
    if not data:
        return None
    codes = pool_codes(table_id, prev_date)
    values = [
        (data[code][0] - data[code][1]) / data[code][1] * 100.0
        for code in codes
        if code in data
    ]
    if not values:
        return None
    return {
        "avg_pct": round(sum(values) / len(values), 2),
        "updated_at": _iso(trade_date, "15:00:00"),
        "source": "daily",
    }


def _kline_metrics(trade_date: str, table_id: str, prev_date: str) -> dict[str, Any] | None:
    """回退：整表无库存值时，用 kline_bar 两日最后一根 bar 现算（不复权口径）。"""
    if not _fallback_enabled():
        return None
    codes = pool_codes(table_id, prev_date)
    if not codes:
        return None
    prev_bars = _last_bars(prev_date, codes)
    day_bars = _last_bars(trade_date, codes)
    if not prev_bars or not day_bars:
        return None

    values: list[float] = []
    last = ""
    for code in codes:
        prev_bar = prev_bars.get(code)
        day_bar = day_bars.get(code)
        if not prev_bar or not day_bar:
            continue
        prev_close, _ = prev_bar
        day_close, day_time = day_bar
        if prev_close <= 0 or day_close <= 0:
            continue
        values.append((day_close - prev_close) / prev_close * 100.0)
        stamp = _iso(trade_date, day_time)
        if stamp > last:
            last = stamp
    if not values:
        return None
    return {
        "avg_pct": round(sum(values) / len(values), 2),
        "updated_at": last or None,
        "source": "kline",
    }


LIVE_INTERVAL_S = 0.5
_MISSING = object()


def _refresh_session(date: str) -> None:
    """后台任务一拍（live/回放通用）：6 张表各算一次，写入 latest 缓存（并节流落库）。"""
    for table_id in TABLES:
        key = (date, table_id)
        try:
            result = _live_metrics(date, table_id)
        except Exception:  # noqa: BLE001 - 单表失败不影响其它表
            logger.warning("prev_pool: live 计算 %s 失败", table_id, exc_info=True)
            result = None
        with _lock:
            if len(_live_latest) >= _CACHE_MAX * len(TABLES):
                _live_latest.clear()
            _live_latest[key] = dict(result) if result else None


async def watch_forever() -> None:
    """live/回放后台任务：独立于看板订阅者，保证会话日数据一定被写入。"""
    logger.info("prev_pool: 后台任务启动（间隔 %.1fs）", LIVE_INTERVAL_S)
    try:
        while True:
            await asyncio.sleep(LIVE_INTERVAL_S)
            try:
                _refresh_session(_session_date())
            except Exception:  # noqa: BLE001
                logger.warning("prev_pool: 后台任务本拍失败", exc_info=True)
    except asyncio.CancelledError:
        logger.info("prev_pool: 后台任务停止")
        raise


def metrics(trade_date: str, table_id: str) -> dict[str, Any] | None:
    """返回 ``{avg_pct, updated_at, source}``；无数据/未到 09:25 → ``None``。"""
    if table_id not in _TABLE_SET or not trade_date:
        return None
    prev_date = prev_trade_date(trade_date)
    if not prev_date:
        return None

    if _in_session(trade_date):
        key = (trade_date, table_id)
        with _lock:
            cached = _live_latest.get(key, _MISSING)
        if cached is _MISSING:
            cached = _live_metrics(trade_date, table_id)
        if cached is not None:
            return dict(cached)
        # tick 口径没有有效样本（未到 09:25 / 当天启动较晚 / 盘后重启）：
        # 回落已落库值 → kline，而不是直接把表头显示成 "-"。
        if not _replay_clock_ok():
            return None
        stored = _stored_metrics(prev_date, table_id)
        if stored is not None:
            return stored
        daily = _daily_metrics(trade_date, table_id, prev_date)
        if daily is not None:
            return daily
        # live 不再做重 kline 回退（kline 全表扫描首次可能数秒，避免卡看板）；
        # 历史日期才走 kline 兜底。
        return None

    if not _replay_clock_ok():
        return None

    key = (table_id, trade_date)
    now = time.monotonic()
    with _lock:
        cached = _hist_cache.get(key)
        if cached and now < cached[0]:
            return dict(cached[1]) if cached[1] else None

    result = _stored_metrics(prev_date, table_id)
    if result is None:
        result = _daily_metrics(trade_date, table_id, prev_date)
    if result is None:
        result = _kline_metrics(trade_date, table_id, prev_date)

    ttl = _CACHE_TTL_S if trade_date == _today() else _HIST_TTL_STATIC
    with _lock:
        if len(_hist_cache) >= _CACHE_MAX * len(TABLES):
            _hist_cache.clear()
        _hist_cache[key] = (now + ttl, dict(result) if result else None)
    return result


def prewarm(trade_date: str) -> None:
    """回放切日时预热：把 6 张表的历史值算进缓存，避免首帧卡住。"""
    if not trade_date or _is_live(trade_date):
        return
    for table_id in TABLES:
        try:
            metrics(trade_date, table_id)
        except Exception:  # noqa: BLE001
            logger.warning("prev_pool: 预热 %s %s 失败", trade_date, table_id, exc_info=True)


def clear_cache() -> None:
    """清空进程内缓存（测试用）。"""
    global _last_live_date, _last_replay_date
    with _lock:
        _prev_cache.clear()
        _pool_cache.clear()
        _hist_cache.clear()
        _bars_cache.clear()
        _daily_cache.clear()
        _last_persist.clear()
        _live_latest.clear()
        _last_live_date = ""
        _last_replay_date = ""
