"""集合竞价跟踪：涨停集合（09:15-09:25）+ 09:25 竞价快照落库。

集合竞价阶段无最新成交价，使用 bid_p1/ask_p1（竞价撮合价）判断涨停。
验证结论：09:15-09:24 期间 bid_p1 == ask_p1，09:25:00 价格分化。

竞价快照（看板「竞价涨幅 / 竞价金额」列的唯一来源）：
每只股票取 09:25:00 首条 tick 的撮合价与累计成交额，09:30 前落库到 immutable.db.auction_limit。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import TYPE_CHECKING

from . import state as market_state
from ..quote.codes import to_ts_code

if TYPE_CHECKING:
    from ..quote.models import Tick

logger = logging.getLogger(__name__)

# 竞价快照采集时窗（含 09:25 撮合结果），落库时点为 09:30 前
AUCTION_SNAPSHOT_START = "09:25:00"
AUCTION_SNAPSHOT_END = "09:30:00"

# 已落库的交易日（避免逐 tick 重复写库）
_flushed_dates: set[str] = set()


def is_auction_time(tick_time: str) -> bool:
    """判断是否为集合竞价时段（09:15:00 <= time < 09:25:00）。"""
    return "09:15:00" <= tick_time < "09:25:00"


def update_auction_limit(tick: Tick) -> None:
    """根据 tick 更新集合竞价涨停集合。
    
    逻辑：
    - 09:15-09:24：bid_p1 >= upper_limit 且 bid_v1 > 0 → 加入竞价涨停
    - bid_p1 < upper_limit → 移出竞价涨停
    - >= 09:25:00 → 清空（连续竞价开始）
    """
    if is_auction_time(tick.time):
        ts_code = to_ts_code(tick.code)
        
        # 竞价涨停判断：bid_p1 >= upper_limit 且有买单
        if tick.bid_p1 > 0 and tick.upper_limit > 0 and tick.bid_p1 >= tick.upper_limit and tick.bid_v1 > 0:
            market_state.auction_limit_up[ts_code] = {
                "ts_code": ts_code,
                "name": market_state.stock_names.get(ts_code, tick.code),
                "bid_p": tick.bid_p1,
                "bid_v": tick.bid_v1,
                "upper_limit": tick.upper_limit,
                "time": tick.time,
                # 最近实际交易日是否涨停：1/0/None（None=未知）
                "is_limit_up": market_state.prev_limit_state.get(ts_code),
            }
        # bid_p1 跌破涨停价 → 移出
        elif ts_code in market_state.auction_limit_up and tick.bid_p1 < tick.upper_limit:
            del market_state.auction_limit_up[ts_code]
            
    elif tick.time >= "09:25:00" and market_state.auction_limit_up:
        # 连续竞价开始，清空竞价涨停集合
        count = len(market_state.auction_limit_up)
        market_state.auction_limit_up.clear()
        logger.info("auction: 09:25 连续竞价开始，清空竞价涨停 %d 只", count)


def record_auction_snapshot(tick: Tick, trade_date: str = "") -> None:
    """采集每只股票 09:25 竞价快照，并在 09:30 前落库一次。

    竞价快照每只股票只记一次（09:25 首条 tick 为准）；落库后内存保留，供当日降级读取。

    ``open_price`` 存 09:25 撮合价（= 当日开盘价），无撮合价记 NULL；``pct_chg`` 仍按
    既有口径（撮合价缺失回落买一价），两者不互相顶替。
    """
    time_text = tick.time[:8]
    if AUCTION_SNAPSHOT_START <= time_text < AUCTION_SNAPSHOT_END:
        ts_code = to_ts_code(tick.code)
        if ts_code not in market_state.auction_snapshot:
            # 09:25 撮合价 = 当日开盘价；无撮合价时记 NULL（不拿买一价冒充）。
            matched = tick.price if tick.price > 0 else None
            # 竞价涨幅沿用历史口径：无撮合价时回落买一价（看板 #12 列语义不变）。
            price = matched if matched is not None else tick.bid_p1
            pre_close = tick.pre_close
            market_state.auction_snapshot[ts_code] = {
                "ts_code": ts_code,
                "bid_p": tick.bid_p1,
                "bid_v": tick.bid_v1,
                "upper_limit": tick.upper_limit,
                "time": time_text,
                "pre_close": pre_close,
                "pct_chg": round((price / pre_close - 1) * 100, 2) if pre_close > 0 and price > 0 else None,
                # 竞价成交额 = 09:25 撮合后的累计成交额（tick 原始字段，元）
                "amount": float(tick.acc_turover) if tick.acc_turover else None,
                # 09:25 撮合价（= 开盘价）：盘中表「开盘即涨停」排除判据用，
                # 见 board/_snapshot_common.write_intraday_snapshot。
                "open_price": matched,
            }
        return
    if time_text >= AUCTION_SNAPSHOT_END:
        flush_auction_snapshot(trade_date)


def flush_auction_snapshot(trade_date: str = "") -> int:
    """把 09:25 竞价快照落库（看板历史/盘中查询用），返回写入行数。"""
    if not market_state.auction_snapshot or trade_date in _flushed_dates:
        return 0
    from ..persistence.persist_bootstrap import persist_auction_snapshot

    date = trade_date or datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")
    count = persist_auction_snapshot(dict(market_state.auction_snapshot), date)
    _flushed_dates.add(date)
    return count


def reset_auction_state(trade_date: str = "") -> None:
    """模式切换到回放时重置竞价状态：内存快照 + 涨停集合 + 落库门闩，并清当日 auction_limit。

    背景：后端启动先跑 live（从 MDBX 续传游标、全速），会以空快照 flush 一次，把当天
    记入 ``_flushed_dates``；随后 replay 到 09:30 真正 flush 时被跳过，导致 auction_limit
    恒空。切换回放时清掉门闩与内存，保证 replay 能正常落库。
    """
    market_state.auction_snapshot.clear()
    market_state.auction_limit_up.clear()
    if trade_date:
        _flushed_dates.discard(trade_date)
    else:
        _flushed_dates.clear()
    if not trade_date:
        return
    try:
        conn = sqlite3.connect(
            os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db"), timeout=30
        )
        try:
            conn.execute("DELETE FROM auction_limit WHERE trade_date = ?", (trade_date,))
            conn.commit()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("auction: 清空 auction_limit(%s) 失败: %s", trade_date, exc)
    # 整表已删：必须让看板跨轮次缓存失效，否则竞价涨幅/金额会继续用旧值（见 board/sources.py）
    try:
        from ..board.sources import invalidate_board_reads

        invalidate_board_reads()
    except Exception:  # noqa: BLE001
        logger.debug("auction: 清看板缓存失败", exc_info=True)


def get_auction_limit_list() -> list[dict]:
    """返回当前竞价涨停列表（按 ts_code 排序）。"""
    return sorted(market_state.auction_limit_up.values(), key=lambda x: x["ts_code"])
