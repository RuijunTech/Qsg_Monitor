"""首板快照类端点的共享脚手架。

只放各表共用的**基础件**（数值解析、时间、SQLite 连接、读表组行、响应信封骨架），
不放任何单表的池规则 / 写入窗口——那些留在 ``first_board_auction.py`` /
``first_board_intraday.py``，以保持各表逻辑独立。

响应信封 ``{date, groups}`` 复用 `BoardPanels` 的 6 表结构，**不含** `market_time/session`
（2026-09 决策：新端点不再返回这两个字段）。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from typing import Any

from . import groups, panels, sources
from ..persistence.snapshot_reader import MarketSnapshotReader

logger = logging.getLogger(__name__)

SNAPSHOT_SEGMENT = os.getenv("MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_aggregation_snapshot")
# 09:30:00 的当日纳秒值：tick_time >= 该值即连续竞价
AUCTION_END_NS = (9 * 3600 + 30 * 60) * 1_000_000_000
# 09:25:00 集合竞价撮合时点：此后以撮合价（`price`）作为入池竞价价
AUCTION_MATCH_NS = (9 * 3600 + 25 * 60) * 1_000_000_000
# 竞价窗口（与 `/market` 的 is_auction 口径一致）：09:15–09:30 开盘竞价、14:57–15:00 收盘竞价
AUCTION_RANGES_SEC = (
    (9 * 3600 + 15 * 60, 9 * 3600 + 30 * 60),
    (14 * 3600 + 57 * 60, 15 * 3600),
)

# 快照表的列（各表一致）
READ_COLUMNS = "ts_code, time, pct_chg, amount, price, auction_pct, auction_amount"


def read_snapshots() -> dict[str, dict[str, Any]]:
    """读一次 shm 全市场快照（多张首板/连板表共用同一份，避免重复读）。"""
    reader = MarketSnapshotReader(SNAPSHOT_SEGMENT)
    if not reader.open():
        return {}
    try:
        return reader.read_snapshots()
    except Exception as exc:  # noqa: BLE001
        logger.warning("快照读取: 读共享内存快照失败: %s", exc)
        return {}
    finally:
        reader.close()


def market_tick_count() -> int:
    """行情快照累计 tick 数（“有没有新行情推送”的廉价信号）。

    只读 shm Meta（单次 struct.unpack），随每条 tick 单调 +1；没有新行情时不变。
    段不可用返回 -1（调用方应据此**不跳过**）。每次 open/close，规避段重建后 mmap 失效。
    """
    reader = MarketSnapshotReader(SNAPSHOT_SEGMENT)
    if not reader.open():
        return -1
    try:
        return reader.tick_count()
    finally:
        reader.close()


def write_auction_snapshot(
    table: str,
    trade_date: str,
    snapshots: dict[str, dict[str, Any]],
    eligible: Any,
    align_price: bool = False,
) -> int:
    """竞价类快照表写入，按阶段推进：**09:25 撮合结算后名单冻结，之后只改字段不改行数**。

    ``eligible(limit_times) -> bool`` 是各表自己的"昨日"池判据（首板 `== 0` / 连板 `>= 1`）。
    契约 §3：池 = **09:25 竞价价 ≥ 涨停价**。

    - `09:15–09:25`（集合竞价观察）：**实时观察列表，行数随行情增删**——虚拟撮合价 `bid_p1 ≥ 涨停价`
      即 UPSERT 入池，跌出涨停价即 DELETE 移出；此阶段 `金额/竞价金额` 都取**虚拟撮合金额**
      `bid_p1 × bid_v1`（尚未撮合，累计成交额恒 0）；
    - `09:25–09:30`（撮合结算）：按撮合价 `price` 做名单**最终确认**——成交在涨停价的
      UPSERT（含冻结列 `auction_pct/auction_amount`），未成交在涨停价的临时行删除
      （避免"闪现一下涨停价就撤单"的票污染全表，如 000509）；
    - `>=09:30`（名单冻结）：**行数固定**——只更新已入表行的实时列 `time/pct_chg/amount/price`，
      冻结列 `auction_pct/auction_amount` 不动。

    ``align_price=True`` 时，``#11 最新价`` 按竞价价对齐（仅首板组两张表）；``#12 竞价涨幅``
    无论是否对齐都取竞价价：竞价窗口内 shm `last_price` 恒 0（没有连续成交），
    只有 `bid_p1`/撮合价有效，不能用原始 last_price 算（否则恒 null）。
    """
    prev_limit = sources.load_prev_limit(trade_date)
    conn = connect()
    written = 0
    try:
        existing = existing_codes(conn, table, trade_date)
        for ts_code, snap in snapshots.items():
            if not ts_code:
                continue
            tick_ns = int(number(snap.get("tick_time_ns")) or 0)
            if tick_ns <= 0:
                continue  # 槽已登记 symbol 但本 tick 未写入，跳过以免用空值覆盖已入表行
            raw_price = number(snap.get("price"))
            pre_close = number(snap.get("pre_close"))
            amount = number(snap.get("amount"))
            time_text = ns_to_hms(tick_ns)
            value = pct_chg(raw_price, pre_close)  # #6 涨幅：tick 当前价（竞价窗口为 0 → null，读时降级）
            aligned = market_aligned_price(snap, tick_ns)  # 竞价窗口内 bid_p1，其余 last_price
            price = aligned if align_price else raw_price  # #11 最新价
            # 竞价价：09:25 撮合前 = 虚拟撮合价（bid_p1）；撮合后 = 撮合价（price，缺失回落 bid_p1）。
            # #12 竞价涨幅用竞价价算（竞价窗口内 shm last_price=0，不能用它）。
            auction_price = raw_price if (tick_ns >= AUCTION_MATCH_NS and (raw_price or 0) > 0) else aligned
            auction_value = pct_chg(auction_price, pre_close)
            # ── 阶段 1：09:15–09:25 集合竞价观察——实时列表：虚拟撮合价 `bid_p1 ≥ 涨停价` 即入池，
            #    跌出涨停价即移出（行数随行情增删，不再"触过板就永久留表"） ──
            if tick_ns < AUCTION_MATCH_NS:
                if not eligible(int_(prev_limit.get(ts_code, {}).get("limit_times"))):
                    continue
                bid_p = number(snap.get("bid_p1"))
                upper_limit = number(snap.get("upper_limit"))
                if not (upper_limit and upper_limit > 0):
                    continue  # 缺涨停价无法判定，不动已入表行
                if not (bid_p and bid_p > 0 and bid_p >= upper_limit):
                    if ts_code in existing:  # 跌出涨停价 → 移出实时观察列表
                        conn.execute(
                            f"DELETE FROM {table} WHERE trade_date=? AND ts_code=?", (trade_date, ts_code)
                        )
                        existing.discard(ts_code)
                        written += 1
                    continue
                # 竞价窗口内尚未撮合，shm 累计成交额 `amount` 恒 0；此阶段「金额」与
                # 「竞价金额」都取**虚拟撮合金额** = 虚拟撮合价 × 虚拟匹配量（bid_p1 × bid_v1）。
                # `bid_v1` 缺失（None）→ 写 NULL（契约 §2.1：缺失必须是 null，不得用 0.0 兜底）；
                # 0 是合法值（虚拟匹配量确为 0 股）→ 原样写 0.0。
                # 09:25 撮合（tick_ns >= AUCTION_MATCH_NS）后恢复用真实累计成交额。
                bid_v = number(snap.get("bid_v1"))
                virtual_amount = bid_p * bid_v if bid_v is not None else None
                conn.execute(
                    f"INSERT INTO {table} "
                    "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(trade_date, ts_code) DO UPDATE SET "
                    "time=excluded.time, pct_chg=excluded.pct_chg, amount=excluded.amount, price=excluded.price, "
                    "auction_pct=excluded.auction_pct, auction_amount=excluded.auction_amount",
                    (trade_date, ts_code, time_text, value, virtual_amount, price, auction_value, virtual_amount),
                )
                existing.add(ts_code)
                written += 1
                continue

            # ── 阶段 2：09:25–09:30 撮合结算——按撮合价做名单最终确认（可增删） ──
            # 成交在涨停价 → UPSERT（含冻结列）；未成交在涨停价的临时代删除
            # （避免"闪现一下涨停价就撤单"的票污染全表，如 000509）。
            if tick_ns < AUCTION_END_NS:
                if not eligible(int_(prev_limit.get(ts_code, {}).get("limit_times"))):
                    continue
                upper_limit = number(snap.get("upper_limit"))
                if not (upper_limit and upper_limit > 0):
                    continue
                if not (auction_price and auction_price >= upper_limit):
                    if ts_code in existing:
                        conn.execute(
                            f"DELETE FROM {table} WHERE trade_date=? AND ts_code=?", (trade_date, ts_code)
                        )
                        existing.discard(ts_code)
                        written += 1
                    continue
                conn.execute(
                    f"INSERT INTO {table} "
                    "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(trade_date, ts_code) DO UPDATE SET "
                    "time=excluded.time, pct_chg=excluded.pct_chg, amount=excluded.amount, price=excluded.price, "
                    "auction_pct=excluded.auction_pct, auction_amount=excluded.auction_amount",
                    (trade_date, ts_code, time_text, value, amount, price, auction_value, amount),
                )
                existing.add(ts_code)
                written += 1
                continue

            # ── 阶段 3：>=09:30 名单冻结——只更新已入表行的实时列，冻结列不动 ──
            if ts_code in existing:
                conn.execute(
                    f"UPDATE {table} SET time=?, pct_chg=?, amount=?, price=? "
                    "WHERE trade_date=? AND ts_code=?",
                    (time_text, value, amount, price, trade_date, ts_code),
                )
                written += 1
        conn.commit()
    finally:
        conn.close()
    return written


def write_intraday_snapshot(
    table: str,
    trade_date: str,
    snapshots: dict[str, dict[str, Any]],
    eligible: Any,
    align_price: bool = False,
) -> int:
    """盘中类快照表写入（实时视图）：`>=09:30` 且满足判据才 UPSERT，否则 DELETE。

    入池判据仍用**原始** `price`；``align_price=True`` 时只把存入的 ``price``（#11）按 `/market` 口径对齐。
    """
    prev_limit = sources.load_prev_limit(trade_date)
    conn = connect()
    written = 0
    try:
        existing = existing_codes(conn, table, trade_date)
        for ts_code, snap in snapshots.items():
            if not ts_code:
                continue
            tick_ns = int(number(snap.get("tick_time_ns")) or 0)
            if tick_ns < AUCTION_END_NS:
                continue  # <09:30 是竞价表的窗口，本表一个字节都不动（含 tick_ns<=0）
            raw_price = number(snap.get("price"))
            upper_limit = number(snap.get("upper_limit"))
            qualifies = (
                eligible(int_(prev_limit.get(ts_code, {}).get("limit_times")))
                and raw_price is not None
                and raw_price > 0
                and upper_limit is not None
                and upper_limit > 0
                and raw_price >= upper_limit
            )
            if qualifies:
                price = market_aligned_price(snap, tick_ns) if align_price else raw_price  # #11
                conn.execute(
                    f"INSERT INTO {table} "
                    "(trade_date, ts_code, time, pct_chg, amount, price) VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(trade_date, ts_code) DO UPDATE SET "
                    "time=excluded.time, pct_chg=excluded.pct_chg, amount=excluded.amount, price=excluded.price",
                    (
                        trade_date,
                        ts_code,
                        ns_to_hms(tick_ns),
                        pct_chg(raw_price, number(snap.get("pre_close"))),
                        number(snap.get("amount")),
                        price,
                    ),
                )
                existing.add(ts_code)
                written += 1
            elif ts_code in existing:
                conn.execute(f"DELETE FROM {table} WHERE trade_date=? AND ts_code=?", (trade_date, ts_code))
                existing.discard(ts_code)
                written += 1
        conn.commit()
    finally:
        conn.close()
    return written


def number(value: Any) -> float | None:
    try:
        return float(value) if value is not None and value != "" else None
    except (TypeError, ValueError):
        return None


def int_(value: Any, default: int = 0) -> int:
    parsed = number(value)
    return int(parsed) if parsed is not None else default


def is_auction_ns(tick_ns: int) -> bool:
    """该 tick 是否落在竞价窗口（与 `/market` 一致）。"""
    secs = tick_ns // 1_000_000_000
    return any(start <= secs < end for start, end in AUCTION_RANGES_SEC)


def market_aligned_price(snap: dict[str, Any], tick_ns: int) -> float | None:
    """与 `/market` 对齐的「最新价」（仅首板组两张表用）。

    竞价窗口内用 `bid_p1`（无则 `price`），其余用 `price`（无则 `bid_p1`）；`≤0 → None`
    （非正价格不是合法成交价，按缺失处理）。
    """
    raw = number(snap.get("price"))
    bid = number(snap.get("bid_p1"))
    if is_auction_ns(tick_ns):
        price = bid if (bid or 0) > 0 else raw
    else:
        price = raw if (raw or 0) > 0 else bid
    return price if (price or 0) > 0 else None


def ns_to_hms(ns: int) -> str:
    if ns <= 0:
        return ""
    secs = ns // 1_000_000_000
    hour, rem = divmod(secs, 3600)
    minute, second = divmod(rem, 60)
    return f"{hour:02d}:{minute:02d}:{second:02d}"


def pct_chg(price: float | None, pre_close: float | None) -> float | None:
    """涨幅（%）。非正价格按缺失处理（0 不是合法成交价），不编造 -100%。"""
    if price is None or pre_close is None or price <= 0 or pre_close <= 0:
        return None
    return round((price - pre_close) / pre_close * 100, 2)


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(sources.immutable_db_path(), timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def existing_codes(conn: sqlite3.Connection, table: str, trade_date: str) -> set[str]:
    return {str(row[0]) for row in conn.execute(f"SELECT ts_code FROM {table} WHERE trade_date = ?", (trade_date,))}


def build_rows(
    table: str, strategy_id: str, trade_date: str, own_auction: bool = False
) -> list[dict[str, Any]]:
    """读快照表 → 13 列行（tick 派生列取自表；非 tick 列从权威来源拼）。

    ``#12 竞价涨幅`` / ``#13 竞价金额`` 的来源**按表区分**（不是兑底）：
    - 竞价类表（``own_auction=True``，首板竞价01 / 连板竞价05）：用**表自己**的
      ``auction_pct/auction_amount``——写入端在 ``<09:30`` 从实时行情（shm）冻结；
    - 其余表（盘中×2 / 翘板 / 容量）：取全市场 09:25 竞价快照 ``auction_limit``。
    """
    rows = sources._select(table, READ_COLUMNS, "trade_date = ?", (trade_date,))
    if not rows:
        return []
    names = sources.load_names(trade_date)
    float_mv = sources.load_float_mv()
    float_shares = sources.load_float_shares()
    # 当日口径：daily_basic 盘中未发布 → 用「流通股本 × 最新价」现算；历史日期保持当日 circ_mv
    intraday_mv = trade_date == sources.today()
    scores = sources.load_strategy_scores(trade_date)
    # 竞价类表不关 auction_limit；其余表才读它
    auction = {} if own_auction else sources.load_auction(trade_date)
    codes = [str(row["ts_code"]) for row in rows]
    events = sources.load_event_contexts(codes)

    result: list[dict[str, Any]] = []
    for row in rows:
        ts_code = str(row["ts_code"])
        event = events.get(ts_code, {})
        score = scores.get(ts_code, {})
        if own_auction:
            auction_pct = number(row["auction_pct"])
            auction_amount = number(row["auction_amount"])
        else:
            auc = auction.get(ts_code) or {}
            auction_pct = number(auc.get("pct_chg"))
            auction_amount = number(auc.get("amount"))
        row_pct_chg = number(row["pct_chg"])
        if own_auction and row_pct_chg is None:
            # 竞价窗口内 shm last_price=0 → #6 实时涨幅缺失；按契约 §2 #6 降级用同源的竞价涨幅。
            row_pct_chg = auction_pct
        result.append(
            {
                "row_id": ts_code,
                "time": row["time"],
                "topics": sources.load_topics(ts_code) or list(event.get("topics") or []),
                "reason": event.get("reason"),
                "news": event.get("news"),
                "code": ts_code.split(".")[0],
                "name": names.get(ts_code) or ts_code.split(".")[0],
                "pct_chg": row_pct_chg,
                "score": score.get("score"),
                "seal_prob": score.get("seal_prob"),
                "amount": number(row["amount"]),
                "float_mv": (
                    sources.intraday_float_mv(
                        float_mv.get(ts_code), float_shares.get(ts_code), number(row["price"])
                    )
                    if intraday_mv
                    else float_mv.get(ts_code)
                ),
                "price": number(row["price"]),
                "auction_pct": auction_pct,
                "auction_amount": auction_amount,
                "hidden": False,
            }
        )
    return result


def strategy_table(table_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    spec = next((item for item in groups.STRATEGY_TABLES if item.id == table_id), None)
    return {
        "id": table_id,
        "name": spec.name if spec else table_id,
        "subtitle": "封板率",
        "seal_rate": None,
        "count": len(rows),
        "rows": rows,
    }


def group_metrics(
    rows_by_table: dict[str, list[dict[str, Any]]],
    table_ids: tuple[str, ...],
    day_prices: dict[str, dict[str, float | None]],
) -> dict[str, Any]:
    """组级四价（契约 §3.2）：组内**可见标的**去重后等权平均，口径实现见 ``sources.group_metrics``。

    与 `/board/panels` 同一套口径：开/高/低 取 ``sources.load_day_prices``（当日内存 tick 快照
    优先 → ``stock_status`` 回落），收取行内「最新价」列（即行内「涨幅」列同一个价）。
    """
    visible = [
        row
        for table_id in table_ids
        for row in rows_by_table.get(table_id, [])
        if not row.get("hidden") and row.get("row_id")
    ]
    ts_codes = [str(row["row_id"]) for row in visible]
    close_prices = {str(row["row_id"]): number(row.get("price")) for row in visible}
    return sources.group_metrics(ts_codes, day_prices, close_prices)


def metrics_from_tables(
    tables: list[dict[str, Any]],
    day_prices: dict[str, dict[str, float | None]],
) -> dict[str, Any]:
    """按**已组装好的组内表**（合并后的 tables）算组级四价，供 merge 阶段重算使用。"""
    rows_by_table = {str(table["id"]): list(table.get("rows") or []) for table in tables}
    return group_metrics(rows_by_table, tuple(rows_by_table), day_prices)


def news_group() -> dict[str, Any]:
    return {
        "id": panels.NEWS_GROUP[0],
        "name": panels.NEWS_GROUP[1],
        "subtitle": panels.NEWS_GROUP[2],
        "tables": [
            {
                "id": "news_supplement",
                "name": "资讯补充",
                "subtitle": "",
                "seal_rate": None,
                "count": 0,
                "rows": [],
            }
        ],
        "metrics": sources.group_metrics([], {}, {}),
        "note": "",
    }


def envelope(date: str, rows_by_table: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """组装 `{date, groups}`：6 张策略表结构齐全，rows 由 rows_by_table 提供，其余为空。"""
    day_prices = sources.load_day_prices(date)
    result_groups: list[dict[str, Any]] = []
    for group_id, group_name, subtitle, table_ids in panels.GROUP_LAYOUT:
        tables = [strategy_table(table_id, rows_by_table.get(table_id, [])) for table_id in table_ids]
        result_groups.append(
            {
                "id": group_id,
                "name": group_name,
                "subtitle": subtitle,
                "tables": tables,
                "metrics": metrics_from_tables(tables, day_prices),
            }
        )
    result_groups.append(news_group())
    return {"date": date, "groups": result_groups}
