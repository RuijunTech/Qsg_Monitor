"""集合竞价涨停跟踪（09:15-09:25）。

集合竞价阶段无最新成交价，使用 bid_p1/ask_p1（竞价撮合价）判断涨停。
验证结论：09:15-09:24 期间 bid_p1 == ask_p1，09:25:00 价格分化。
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from . import state as market_state
from ..quote.codes import to_ts_code

if TYPE_CHECKING:
    from ..quote.models import Tick

logger = logging.getLogger(__name__)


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
            # 检查是否为昨日涨停（连板）
            prev_limit_times = None
            if ts_code in market_state.prev_limit_up:
                prev_limit_times = market_state.prev_limit_up[ts_code].get("limit_times")
            
            market_state.auction_limit_up[ts_code] = {
                "ts_code": ts_code,
                "name": market_state.stock_names.get(ts_code, tick.code),
                "bid_p": tick.bid_p1,
                "bid_v": tick.bid_v1,
                "upper_limit": tick.upper_limit,
                "time": tick.time,
                "prev_limit_times": prev_limit_times,  # None 或昨日连板数
            }
        # bid_p1 跌破涨停价 → 移出
        elif ts_code in market_state.auction_limit_up and tick.bid_p1 < tick.upper_limit:
            del market_state.auction_limit_up[ts_code]
            
    elif tick.time >= "09:25:00" and market_state.auction_limit_up:
        # 连续竞价开始，清空竞价涨停集合
        count = len(market_state.auction_limit_up)
        market_state.auction_limit_up.clear()
        logger.info("auction: 09:25 连续竞价开始，清空竞价涨停 %d 只", count)


def get_auction_limit_list() -> list[dict]:
    """返回当前竞价涨停列表（按 ts_code 排序）。"""
    return sorted(market_state.auction_limit_up.values(), key=lambda x: x["ts_code"])
