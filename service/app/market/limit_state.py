"""按股票维护「最近一个实际交易日是否涨停」的最新状态。

表：``stock_last_limit``

口径（与 docs/domain/board-concepts.md 对齐，但只保留二值状态）：

- ``daily(trade_date)`` 有行 → 该股票当天实际交易过
- ``limit_list_d(trade_date)`` 中 ``limit == 'U'`` → 当天收盘涨停
- ``daily`` 无行 → 停牌/未交易 → **不更新**，保留停牌前最后交易日的状态
- ``list_date > as_of`` → 尚未上市，状态为 unknown

只存布尔状态（不存 limit_times / 2 板 3 板）：

``stock_last_limit(ts_code, last_trade_date, is_limit_up, source, updated_at)``

两种维护方式：

- :func:`resolve_as_of`：从 ``stock_basic`` 初始化全市场，按指定日期回看
  （最多 ``lookback_days`` 个交易日）得到“截至该日”的状态。用于首次建表/重建。
- :func:`update_one_day`：每日增量。只更新当天在 ``daily`` 里出现的股票；
  未出现的股票不更新，自动 carry。停牌因此被跳过。
- :func:`maintain_as_of`：有状态时按交易日向前补跑，没有状态时走
  :func:`resolve_as_of`。
"""
from __future__ import annotations

import logging
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..persistence.schema import init_immutable_db
from . import tushare_remote

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = "/nas/qsg_monitor/state/immutable.db"
#: 初始化时最多向前回看多少个交易日（找不到则置 unknown，不伪造 0）。
DEFAULT_LOOKBACK_DAYS = int(os.getenv("LIMIT_STATE_LOOKBACK_DAYS", "60"))

META_STATE_AS_OF = "stock_last_limit.state_as_of"
META_REQUESTED_DATE = "stock_last_limit.requested_date"
META_LOOKBACK_DAYS = "stock_last_limit.lookback_days"
META_UPDATED_AT = "stock_last_limit.updated_at"

SOURCE_DAILY = "daily"
SOURCE_LOOKBACK = "lookback"
SOURCE_NOT_LISTED = "not_listed"
SOURCE_UNKNOWN = "unknown"

# 回放只读解析的内存缓存：{(as_of, lookback_days): {ts_code: 1/0/None}}
_STATE_CACHE_MAX = 8
_state_cache: dict[tuple[str, int], dict[str, int | None]] = {}
_state_cache_lock = threading.Lock()


def clear_state_cache() -> None:
    """清空只读解析缓存（测试/强制刷新用）。"""
    with _state_cache_lock:
        _state_cache.clear()


class LimitStateError(RuntimeError):
    """状态初始化/维护失败。"""


def _now() -> str:
    return datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")


@contextmanager
def _maintenance_lock(db_path: str):
    """串行化启动维护：多进程同时启动时只让一个进程补跑交易日。

    UPSERT 本身是幂等的；锁只是避免重复请求 Tushare 和并发写锁冲突。
    锁文件放在库同目录，不影响 WAL。
    """
    import fcntl

    lock_path = f"{db_path}.limit_state.lock"
    with open(lock_path, "a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def resolve_db_path(db_path: str | None = None) -> str:
    return db_path or os.getenv("IMMUTABLE_DB", DEFAULT_DB_PATH)


def _validate_date(value: str) -> str:
    try:
        datetime.strptime(value, "%Y%m%d")
    except (TypeError, ValueError) as exc:
        raise LimitStateError(f"日期格式非法：{value!r}（应为 YYYYMMDD）") from exc
    return value


def _connect(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _set_meta(conn: sqlite3.Connection, key: str, value: str, now: str) -> None:
    conn.execute(
        "INSERT INTO sync_meta (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, value, now),
    )


def get_meta(key: str, db_path: str | None = None) -> str | None:
    path = resolve_db_path(db_path)
    conn = _connect(path)
    try:
        row = conn.execute("SELECT value FROM sync_meta WHERE key = ?", (key,)).fetchone()
        return str(row[0]) if row else None
    finally:
        conn.close()


def _fetch_trade_days(start_date: str, end_date: str) -> list[str]:
    """交易日历，降序。"""
    try:
        return tushare_remote.fetch_trade_dates(start_date, end_date)
    except Exception as exc:  # noqa: BLE001
        raise LimitStateError(
            f"trade_cal 拉取失败 [{start_date}, {end_date}]: {exc}"
        ) from exc


def _fetch_codes(trade_date: str) -> set[str]:
    try:
        rows = tushare_remote.fetch_daily_codes(trade_date)
    except Exception as exc:  # noqa: BLE001
        raise LimitStateError(f"daily 拉取失败 date={trade_date}: {exc}") from exc
    return {str(row["ts_code"]) for row in rows if row.get("ts_code")}


def _fetch_limit_up(trade_date: str) -> set[str]:
    try:
        rows = tushare_remote.fetch_limit_up_codes(trade_date)
    except Exception as exc:  # noqa: BLE001
        raise LimitStateError(
            f"limit_list_d 拉取失败 date={trade_date}: {exc}"
        ) from exc
    return {
        str(row["ts_code"])
        for row in rows
        if row.get("limit") == "U" and row.get("ts_code")
    }


def _start_date(as_of: str, lookback_days: int) -> str:
    """给 trade_cal 一个足够宽的日历窗口（交易日数 ≤ 自然日数）。"""
    days = max(30, lookback_days * 3 + 30)
    start = datetime.strptime(as_of, "%Y%m%d") - timedelta(days=days)
    return start.strftime("%Y%m%d")


def _compute_state(
    target_date: str,
    lookback_days: int,
) -> tuple[dict[str, tuple[str | None, int | None, str]], dict[str, Any]]:
    """按指定日期计算全市场状态（**不写库**）。

    返回 ``(state, stats)``；``state[code] = (last_trade_date, is_limit_up, source)``。
    """
    _validate_date(target_date)
    if lookback_days < 0:
        raise LimitStateError("lookback_days 不能为负数")

    try:
        stock_rows = tushare_remote.fetch_stock_basic_listed()
    except Exception as exc:  # noqa: BLE001
        raise LimitStateError(f"stock_basic 拉取失败: {exc}") from exc
    stock_rows = [row for row in stock_rows if row.get("ts_code")]
    if not stock_rows:
        raise LimitStateError("stock_basic 返回空，拒绝计算（避免把全市场写成 unknown）")

    trade_days = _fetch_trade_days(_start_date(target_date, lookback_days), target_date)
    if not trade_days:
        raise LimitStateError(f"trade_cal 在 {target_date} 之前没有交易日")
    effective_date = trade_days[0]
    if effective_date > target_date:
        raise LimitStateError(
            f"trade_cal 返回了未来日期 effective={effective_date} target={target_date}"
        )
    if effective_date != target_date:
        logger.warning(
            "limit_state: %s 非交易日，按最近交易日 %s 构建", target_date, effective_date
        )

    all_codes = {str(row["ts_code"]) for row in stock_rows}
    listed = {
        str(row["ts_code"])
        for row in stock_rows
        if (row.get("list_date") or "00000000") <= effective_date
    }
    not_listed = all_codes - listed

    traded = _fetch_codes(effective_date) & listed
    limit_up = _fetch_limit_up(effective_date) if traded else set()

    # code -> (last_trade_date, is_limit_up, source)
    state: dict[str, tuple[str | None, int | None, str]] = {
        code: (effective_date, 1 if code in limit_up else 0, SOURCE_DAILY)
        for code in traded
    }

    missing = listed - traded
    missing_initial = len(missing)
    resolved_lookback = 0
    max_lookback_used = 0
    for offset, day in enumerate(trade_days[1 : 1 + lookback_days], start=1):
        if not missing:
            break
        traded_day = _fetch_codes(day) & missing
        if not traded_day:
            continue
        up_day = _fetch_limit_up(day)
        for code in traded_day:
            state[code] = (day, 1 if code in up_day else 0, SOURCE_LOOKBACK)
        resolved_lookback += len(traded_day)
        missing -= traded_day
        max_lookback_used = offset
        logger.debug(
            "limit_state: %s 回看到 %s，解析 %d 只（剩余 %d）",
            target_date,
            day,
            len(traded_day),
            len(missing),
        )

    for code in listed - set(state):
        state[code] = (None, None, SOURCE_UNKNOWN)
    for code in not_listed:
        state[code] = (None, None, SOURCE_NOT_LISTED)

    stats = {
        "requested_date": target_date,
        "effective_date": effective_date,
        "stock_basic": len(all_codes),
        "listed": len(listed),
        "not_listed": len(not_listed),
        "traded": len(traded),
        "missing": missing_initial,
        "resolved_effective": len(traded),
        "resolved_lookback": resolved_lookback,
        "unresolved": len(missing),
        "max_lookback_days": max_lookback_used,
        "limit_up": sum(1 for _, is_up, _ in state.values() if is_up == 1),
    }
    return state, stats


def build_limit_state_map(
    as_of_date: str,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
) -> dict[str, int | None]:
    """按指定日期**只读**计算首板/连板状态（不写 ``stock_last_limit``）。

    回放 11/10 需要 ``as_of=11/09`` 的状态；不能读当前最新表（可能是 11/10，
    属于未来数据）。返回 ``{ts_code: 1 | 0 | None}``，其中 None=未知。

    结果按 ``(as_of_date, lookback_days)`` 进程内缓存，避免重复回看 Tushare。
    """
    key = (as_of_date, lookback_days)
    with _state_cache_lock:
        cached = _state_cache.get(key)
    if cached is not None:
        return dict(cached)

    state, stats = _compute_state(as_of_date, lookback_days)
    result = {code: is_up for code, (_, is_up, _) in state.items()}
    with _state_cache_lock:
        if len(_state_cache) >= _STATE_CACHE_MAX:
            _state_cache.pop(next(iter(_state_cache)), None)
        _state_cache[key] = result
    logger.info("limit_state: 只读解析完成 %s", stats)
    return dict(result)


def resolve_as_of(
    target_date: str,
    db_path: str | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
) -> dict[str, Any]:
    """按指定日期**重建**全市场状态并写入 ``stock_last_limit``。

    流程与 :func:`build_limit_state_map` 相同；区别是这里会清空并重写最新表。
    回放/历史日期请使用只读的 :func:`build_limit_state_map`，不要调用本函数。
    """
    _validate_date(target_date)
    if lookback_days < 0:
        raise LimitStateError("lookback_days 不能为负数")
    path = resolve_db_path(db_path)
    init_immutable_db(path)

    state, stats = _compute_state(target_date, lookback_days)
    now = _now()
    conn = _connect(path)
    try:
        with conn:
            conn.execute("DELETE FROM stock_last_limit")
            conn.executemany(
                "INSERT INTO stock_last_limit "
                "(ts_code, last_trade_date, is_limit_up, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    (code, last_date, is_up, source, now)
                    for code, (last_date, is_up, source) in state.items()
                ],
            )
            _set_meta(conn, META_STATE_AS_OF, stats["effective_date"], now)
            _set_meta(conn, META_REQUESTED_DATE, target_date, now)
            _set_meta(conn, META_LOOKBACK_DAYS, str(lookback_days), now)
            _set_meta(conn, META_UPDATED_AT, now, now)
    finally:
        conn.close()

    stats["mode"] = "rebuild"
    logger.info("limit_state: 重建完成 %s", stats)
    return stats


def update_one_day(trade_date: str, db_path: str | None = None) -> dict[str, Any]:
    """增量维护某一天：只更新当天在 ``daily`` 中出现的股票。

    - 当天交易过的股票：写 ``last_trade_date=trade_date``，按 ``limit_list_d`` 的 U 写 0/1
    - 当天没交易的股票：**不更新**，保留停牌前状态（carry）
    - ``limit_list_d`` 的 D/Z 一律写 0

    调用前应已有初始化状态；如果表为空，请先走 :func:`resolve_as_of`。
    """
    _validate_date(trade_date)
    path = resolve_db_path(db_path)
    init_immutable_db(path)

    cal = _fetch_trade_days(trade_date, trade_date)
    if trade_date not in cal:
        raise LimitStateError(f"{trade_date} 不是交易日，不能做增量维护")

    traded = _fetch_codes(trade_date)
    limit_up = _fetch_limit_up(trade_date) if traded else set()
    now = _now()

    conn = _connect(path)
    try:
        existing = conn.execute("SELECT COUNT(*) FROM stock_last_limit").fetchone()[0]
        if not existing:
            raise LimitStateError(
                "stock_last_limit 为空，请先运行 resolve_as_of 做全量初始化"
            )
        with conn:
            conn.executemany(
                "INSERT INTO stock_last_limit "
                "(ts_code, last_trade_date, is_limit_up, source, updated_at) "
                "VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(ts_code) DO UPDATE SET "
                "last_trade_date=excluded.last_trade_date, "
                "is_limit_up=excluded.is_limit_up, "
                "source=excluded.source, "
                "updated_at=excluded.updated_at",
                [
                    (
                        code,
                        trade_date,
                        1 if code in limit_up else 0,
                        SOURCE_DAILY,
                        now,
                    )
                    for code in traded
                ],
            )
            _set_meta(conn, META_STATE_AS_OF, trade_date, now)
            _set_meta(conn, META_UPDATED_AT, now, now)
    finally:
        conn.close()

    stats = {
        "mode": "incremental",
        "trade_date": trade_date,
        "updated": len(traded),
        "limit_up": len(traded & limit_up),
        "carried": 0,
    }
    logger.info("limit_state: 增量完成 %s", stats)
    return stats


def maintain_as_of(
    target_date: str,
    db_path: str | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    rebuild: bool = False,
) -> dict[str, Any]:
    """把状态维护到 ``target_date``（含当日）。

    - ``rebuild=True`` 或表为空 → :func:`resolve_as_of` 全量重建
    - 已有 ``state_as_of < target_date`` → 按交易日逐日 :func:`update_one_day`
    - ``state_as_of >= target_date`` → no-op（latest 表不能回退）

    启动时调用本函数即可：已处理过则零网络请求；漏跑则逐日补；
    多进程同时启动由库同目录的 flock 串行化。
    """
    _validate_date(target_date)
    path = resolve_db_path(db_path)
    init_immutable_db(path)

    with _maintenance_lock(path):
        if rebuild:
            return resolve_as_of(target_date, path, lookback_days)

        state_as_of = get_meta(META_STATE_AS_OF, path)
        if not state_as_of:
            return resolve_as_of(target_date, path, lookback_days)
        if state_as_of == target_date:
            return {
                "mode": "up_to_date",
                "state_as_of": state_as_of,
                "target_date": target_date,
            }
        if state_as_of > target_date:
            # 例如服务在 11/10 收盘后已更新到 11/10，11/10 晚些时候重启，
            # 目标仍是“日历上一个交易日”11/09。不能回退，直接 no-op。
            logger.info(
                "limit_state: state_as_of=%s 已新于 target=%s，跳过",
                state_as_of,
                target_date,
            )
            return {
                "mode": "ahead",
                "state_as_of": state_as_of,
                "target_date": target_date,
            }

        days = _fetch_trade_days(state_as_of, target_date)
        days = sorted(day for day in days if state_as_of < day <= target_date)
        if not days:
            return {
                "mode": "no_trade_day",
                "state_as_of": state_as_of,
                "target_date": target_date,
            }

        stats = [update_one_day(day, path) for day in days]
        return {
            "mode": "incremental",
            "state_as_of_before": state_as_of,
            "state_as_of": days[-1],
            "target_date": target_date,
            "days": days,
            "updated": sum(item["updated"] for item in stats),
            "limit_up": sum(item["limit_up"] for item in stats),
        }


def load_state(ts_code: str, db_path: str | None = None) -> dict[str, Any] | None:
    """读单只股票状态；无记录返回 None。"""
    path = resolve_db_path(db_path)
    conn = _connect(path)
    try:
        row = conn.execute(
            "SELECT ts_code, last_trade_date, is_limit_up, source, updated_at "
            "FROM stock_last_limit WHERE ts_code = ?",
            (ts_code,),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    return {
        "ts_code": row[0],
        "last_trade_date": row[1],
        "is_limit_up": row[2],
        "source": row[3],
        "updated_at": row[4],
    }


def load_states(db_path: str | None = None) -> dict[str, dict[str, Any]]:
    """读全部股票状态（5580 行量级，供看板/排查使用）。"""
    path = resolve_db_path(db_path)
    conn = _connect(path)
    try:
        rows = conn.execute(
            "SELECT ts_code, last_trade_date, is_limit_up, source, updated_at "
            "FROM stock_last_limit"
        ).fetchall()
    finally:
        conn.close()
    return {
        row[0]: {
            "ts_code": row[0],
            "last_trade_date": row[1],
            "is_limit_up": row[2],
            "source": row[3],
            "updated_at": row[4],
        }
        for row in rows
    }


def load_limit_up_map(db_path: str | None = None) -> dict[str, int | None]:
    """首板/连板判定用的扁平映射：``{ts_code: 1 | 0 | None}``。"""
    path = resolve_db_path(db_path)
    conn = _connect(path)
    try:
        rows = conn.execute(
            "SELECT ts_code, is_limit_up FROM stock_last_limit"
        ).fetchall()
    finally:
        conn.close()
    return {str(code): value for code, value in rows}


def summary(db_path: str | None = None) -> dict[str, Any]:
    """表内容概览（脚本/排查用）。"""
    path = resolve_db_path(db_path)
    conn = _connect(path)
    try:
        total = conn.execute("SELECT COUNT(*) FROM stock_last_limit").fetchone()[0]
        by_source = dict(
            conn.execute(
                "SELECT source, COUNT(*) FROM stock_last_limit GROUP BY source"
            ).fetchall()
        )
        by_value = dict(
            conn.execute(
                "SELECT is_limit_up, COUNT(*) FROM stock_last_limit GROUP BY is_limit_up"
            ).fetchall()
        )
        meta = dict(conn.execute("SELECT key, value FROM sync_meta").fetchall())
    finally:
        conn.close()
    return {
        "db": path,
        "total": total,
        "by_source": by_source,
        "by_value": by_value,
        "meta": meta,
    }
