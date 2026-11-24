"""ST / 退市整理排除名单的取数、缓存与刷新。

- **live**：``stock_basic`` 当日名称（主判据，同时覆盖 ST 与退市整理）∪ Tushare
  ``stock_st``（权威补充）。``stock_st`` 返回 0 条或抛异常时，在 **09:35 前**
  每 2–5 分钟重试一次；到点仍为空则只保留名称判据并告警，不再重试。
- **replay**：名称不能取「今天」的（``stock_basic`` 只有当日快照），按回放日拉一次：

  - ``bak_basic(D)``：当日全市场名称（ST 名称从这里判定；**不含**退市整理期股票）；
  - ``daily(D)``：当日有行情的代码；
  - ``daily(D) − bak_basic(D)`` = 当日退市整理期股票（已用 ``namechange`` 逐只校验）。

  结果按日期缓存在内存（最近 8 个交易日），同一日期来回 seek 不重复拉。
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from . import exclusions
from .exclusions import derive_exclusions, exclusion_sets

logger = logging.getLogger(__name__)

_TZ = ZoneInfo("Asia/Shanghai")

# 监视任务：检查交易日切换 / 盘中重试
WATCH_INTERVAL_S = 10.0
# stock_st 空结果/失败时的重试间隔：09:00 前更勤，之后放宽
RETRY_INTERVAL_EARLY_S = 120.0
RETRY_INTERVAL_LATE_S = 300.0
# 重试截止（09:35:00）。到点后不再补拉（产品口径）。
RETRY_DEADLINE_SEC = 9 * 3600 + 35 * 60
# 回放名单缓存条数
_CACHE_MAX = 8

_lock = threading.RLock()
# 取数单飞锁：避免监视任务与回放切换同时触发时重复请求 Tushare。
_fetch_lock = threading.Lock()
_cache: dict[tuple[str, str], tuple[frozenset[str], frozenset[str], str]] = {}
# live 名称字典对应的是哪个交易日（用于跨日刷新；空=启动时 main 刚拉过）
_names_date = ""
_remote_state: dict[str, Any] = {
    "trade_date": "",
    "ready": False,
    "last_error": "",
    "last_try_at": "",
    "next_retry_at": "",
}


# ── 时间 / 作用域 ────────────────────────────────────────────────


def _now() -> datetime:
    return datetime.now(_TZ)


def _today() -> str:
    return _now().strftime("%Y%m%d")


def _hms(dt: datetime) -> int:
    return dt.hour * 3600 + dt.minute * 60 + dt.second


def current_scope() -> tuple[str, str]:
    """当前看板交易日与模式：``(trade_date, "live"|"replay")``。

    与 ``main._current_trade_date()`` 同口径：live 取 ``QuoteControl.trade_date``，
    为空则回落日历今天；replay 取回放日期。
    """
    from .. import state as app_state

    ctrl = app_state.quote_control
    if ctrl is not None:
        mode = getattr(getattr(ctrl, "state", None), "mode", "live") or "live"
        date = getattr(ctrl, "trade_date", "") or ""
        if mode == "replay" and date:
            return date, "replay"
        return (date or _today()), "live"
    return _today(), "live"


# ── 取数 ────────────────────────────────────────────────────────


def _tushare_client():
    from ..sector.tushare_client import TushareClient, load_token

    return TushareClient(load_token())


def _refresh_names() -> dict[str, str]:
    """从 Tushare 重拉 ``stock_basic`` 名称字典；失败返回空 dict（调用方降级）。"""
    try:
        from ..market.tushare_remote import fetch_stock_basic

        rows = fetch_stock_basic()
        return {
            str(r["ts_code"]): str(r["name"])
            for r in rows
            if r.get("ts_code") and r.get("name")
        }
    except Exception as exc:  # noqa: BLE001
        logger.warning("board exclusions: 名称字典刷新失败(%s)", exc)
        return {}


def _live_names(trade_date: str) -> dict[str, str]:
    """live 当日名称：``market_state.stock_names``（启动时 stock_basic 拉取）→ DB 兜底。

    跨日（或首次为空）时重拉 ``stock_basic``：名称是 ST / 退市整理的主判据，
    不能只靠启动时那一次（服务跨日不重启时新戴帽股票会漏）。
    """
    global _names_date
    from ..market import state as market_state

    names = dict(market_state.stock_names or {})
    if names and not _names_date:
        # 启动阶段 main 刚按今日拉过 stock_basic，直接认账，避免重复请求。
        _names_date = trade_date
    if names and _names_date == trade_date:
        return names

    fresh = _refresh_names()
    if fresh:
        market_state.stock_names = fresh
        _names_date = trade_date
        return fresh

    if names:
        return names
    try:
        from . import sources

        return {str(k): str(v) for k, v in sources.load_names(trade_date).items()}
    except Exception as exc:  # noqa: BLE001
        logger.warning("board exclusions: 名称字典不可用(%s)", exc)
        return {}


def _fetch_st_codes(trade_date: str) -> tuple[set[str], str]:
    """拉 ``stock_st``；返回 ``(代码集合, 错误信息)``。空集合不视为错误。"""
    try:
        client = _tushare_client()
    except Exception as exc:  # noqa: BLE001
        return set(), f"token: {exc}"
    try:
        rows = client.stock_st(trade_date)
    except Exception as exc:  # noqa: BLE001
        return set(), str(exc)
    finally:
        client.close()
    return {str(r.get("ts_code")) for r in rows if r.get("ts_code")}, ""


def _fetch_live(trade_date: str) -> tuple[frozenset[str], frozenset[str], str, bool, str]:
    """live：名称判据 ∪ stock_st。返回 ``(st, delisting, source, ok, error)``。

    ``ok`` 表示「名称与 stock_st 都已就绪」，未就绪时留给监视任务在 09:35 前重试。
    非交易日直接跳过（不取数、不重试）。
    """
    from ..quote import trade_calendar

    try:
        if not trade_calendar.is_trading_day(trade_date):
            return frozenset(), frozenset(), "非交易日（跳过）", True, ""
    except Exception as exc:  # noqa: BLE001
        logger.warning("board exclusions: 交易日历判定失败 date=%s (%s)", trade_date, exc)

    names = _live_names(trade_date)
    st_from_names, delisting = derive_exclusions(names)
    remote, error = _fetch_st_codes(trade_date)
    st = st_from_names | frozenset(remote)
    ok = bool(remote) and bool(names)
    source = f"names({len(names)})+stock_st({len(remote)})"
    return st, delisting, source, ok, error


def _fetch_replay(trade_date: str) -> tuple[frozenset[str], frozenset[str], str]:
    """replay：``bak_basic`` 当日名称 + ``daily − bak_basic``（退市整理）。"""
    from ..quote import trade_calendar

    try:
        if not trade_calendar.is_trading_day(trade_date):
            return frozenset(), frozenset(), "非交易日（跳过）"
    except Exception as exc:  # noqa: BLE001
        logger.warning("board exclusions: 交易日历判定失败 date=%s (%s)", trade_date, exc)

    client = _tushare_client()
    try:
        bak = client.fetch("bak_basic", {"trade_date": trade_date}, "ts_code,name")
        daily = client.fetch("daily", {"trade_date": trade_date}, "ts_code")
    finally:
        client.close()

    names = {str(r["ts_code"]): r.get("name") or "" for r in bak if r.get("ts_code")}
    st, delisting = derive_exclusions(names)
    daily_codes = {str(r["ts_code"]) for r in daily if r.get("ts_code")}
    # bak_basic 不含退市整理期股票：当日有行情却不在 bak_basic 里 = 退市整理期
    delisting = delisting | frozenset(daily_codes - set(names))
    return st, delisting, f"bak_basic({len(names)})+daily({len(daily_codes)})"


# ── 缓存 / 应用 ─────────────────────────────────────────────────


def _cache_get(mode: str, trade_date: str) -> tuple[frozenset[str], frozenset[str], str] | None:
    key = (mode, trade_date)
    with _lock:
        hit = _cache.pop(key, None)
        if hit is not None:
            _cache[key] = hit  # LRU：命中后移到末尾
        return hit


def _cache_put(mode: str, trade_date: str, st: frozenset[str], delisting: frozenset[str], source: str) -> None:
    key = (mode, trade_date)
    with _lock:
        _cache.pop(key, None)
        _cache[key] = (st, delisting, source)
        while len(_cache) > _CACHE_MAX:
            _cache.pop(next(iter(_cache)))


def _apply(trade_date: str, st: frozenset[str], delisting: frozenset[str], source: str) -> bool:
    """整份应用；**空结果不覆盖已有非空名单**。"""
    cur_st, cur_delisting = exclusion_sets(trade_date)
    if not st and not delisting and (cur_st or cur_delisting):
        logger.warning(
            "board exclusions: %s 本次取数为空，保留已有名单（ST=%d 退市整理=%d）来源=%s",
            trade_date, len(cur_st), len(cur_delisting), source,
        )
        return False
    exclusions.set_exclusions(trade_date, st, delisting, source)
    return True


def _remote_update(trade_date: str, ok: bool, error: str, next_retry_at: str = "") -> None:
    now = _now()
    if not ok and not next_retry_at and _hms(now) < RETRY_DEADLINE_SEC:
        interval = _retry_interval(_hms(now))
        next_retry_at = (now + timedelta(seconds=interval)).isoformat(timespec="seconds")
    with _lock:
        _remote_state.update(
            {
                "trade_date": trade_date,
                "ready": ok,
                "last_error": error,
                "last_try_at": now.isoformat(timespec="seconds"),
                "next_retry_at": next_retry_at,
            }
        )


def refresh_for(trade_date: str, mode: str = "live") -> dict:
    """拉取并应用某交易日的排除名单；返回当前快照（含取数状态）。

    live 的失败结果**不缓存**（留给监视任务在 09:35 前重试）；成功结果与回放
    结果都缓存，重复调用不会再触网。回放拉取失败时按“当日无名单”处理（只记录
    WARNING，不自动重试）；同一日期再次 seek 会重新尝试。
    """
    with _fetch_lock:
        return _refresh_locked(trade_date, mode)


def _refresh_locked(trade_date: str, mode: str) -> dict:
    if mode == "replay":
        hit = _cache_get("replay", trade_date)
        if hit is not None:
            st, delisting, source = hit
            _apply(trade_date, st, delisting, source)
            _remote_update(trade_date, True, "")
            return snapshot()
        try:
            st, delisting, source = _fetch_replay(trade_date)
        except Exception as exc:  # noqa: BLE001
            logger.warning("board exclusions: 回放名单拉取失败 date=%s (%s)，本日不过滤", trade_date, exc)
            _apply(trade_date, frozenset(), frozenset(), "")
            _remote_update(trade_date, False, str(exc))
            return snapshot()
        _cache_put("replay", trade_date, st, delisting, source)
        _apply(trade_date, st, delisting, source)
        _remote_update(trade_date, True, "")
        logger.info(
            "board exclusions: 回放名单 date=%s ST=%d 退市整理=%d 来源=%s",
            trade_date, len(st), len(delisting), source,
        )
        return snapshot()

    st, delisting, source, ready, error = (frozenset(), frozenset(), "", False, "")
    hit = _cache_get("live", trade_date)
    if hit is not None:
        st, delisting, source = hit
        ready = True
    else:
        st, delisting, source, ready, error = _fetch_live(trade_date)
        if ready:
            _cache_put("live", trade_date, st, delisting, source)
    _apply(trade_date, st, delisting, source)
    _remote_update(trade_date, ready, error)
    if ready:
        logger.info(
            "board exclusions: %s ST=%d 退市整理=%d 来源=%s",
            trade_date, len(st), len(delisting), source,
        )
    else:
        logger.warning(
            "board exclusions: %s 名单未就绪（ST=%d 退市整理=%d 来源=%s，错误=%s），09:35 前将重试",
            trade_date, len(st), len(delisting), source, error or "0 条",
        )
    return snapshot()


# ── 监视任务（交易日切换 + 盘中重试）───────────────────────────


def _retry_interval(hms: int) -> float:
    return RETRY_INTERVAL_EARLY_S if hms < 9 * 3600 else RETRY_INTERVAL_LATE_S


async def watch_forever() -> None:
    """始终运行的轻量监视任务：日期切换时刷新；live 空名单在 09:35 前重试。"""
    last_try = time.monotonic()
    deadline_logged = ""
    logger.info("board exclusions: 监视任务启动（间隔 %.0fs）", WATCH_INTERVAL_S)
    try:
        while True:
            await asyncio.sleep(WATCH_INTERVAL_S)
            try:
                date, mode = current_scope()
            except Exception:  # noqa: BLE001
                logger.exception("board exclusions: 读取当前交易日失败")
                continue

            # 用「已应用名单的日期」判断，而不是本地 handled_date：
            # live↔replay 来回切换（同一天也可能先回放再切回）时都要重新取数。
            if date != exclusions.current_date():
                deadline_logged = ""
                last_try = time.monotonic()
                await asyncio.to_thread(refresh_for, date, mode)
                continue

            if mode != "live":
                continue

            now = _now()
            hms = _hms(now)
            if hms >= RETRY_DEADLINE_SEC:
                if deadline_logged != date:
                    deadline_logged = date
                    snap = snapshot()
                    if not snap["ready"]:
                        logger.warning(
                            "board exclusions: %s 09:35 前名单未就绪（%s），今日不再重试；"
                            "当前 ST=%d 退市整理=%d（来源=%s）",
                            date, snap["last_error"] or "0 条",
                            snap["st_count"], snap["delisting_count"], snap["source"],
                        )
                continue

            snap = snapshot()
            if snap["trade_date"] == date and snap["ready"]:
                continue

            interval = _retry_interval(hms)
            if time.monotonic() - last_try < interval:
                continue
            last_try = time.monotonic()
            await asyncio.to_thread(refresh_for, date, "live")
    except asyncio.CancelledError:
        logger.info("board exclusions: 监视任务停止")
        raise


# ── 健康检查 ────────────────────────────────────────────────────


def snapshot() -> dict:
    """当前名单快照 + 最近一次取数状态（health / 日志用）。"""
    snap = exclusions.snapshot()
    with _lock:
        snap["ready"] = _remote_state["ready"]
        snap["last_error"] = _remote_state["last_error"]
        snap["last_try_at"] = _remote_state["last_try_at"]
        snap["next_retry_at"] = _remote_state["next_retry_at"]
        snap["remote_trade_date"] = _remote_state["trade_date"]
    return snap
