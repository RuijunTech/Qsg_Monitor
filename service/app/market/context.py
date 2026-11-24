"""按交易日加载市场上下文：昨日涨停/跌停 + 全市场股票名称。

live 与 replay 共用。replay 切换到某交易日时，用该日的"昨日"(前一交易日)重新加载
连板判定所需的涨停集合，保证回放上下文与所选日期一致（issue #31 问题3）。
"""

from __future__ import annotations

import logging
from typing import Optional

from ..quote.codes import to_ts_code
from . import state as market_state

logger = logging.getLogger(__name__)

_PREV_LIMIT_FIELDS = [
    "ts_code", "name", "close", "pct_chg",
    "limit_times", "limit", "open_times", "first_time",
]


def prev_trade_date(trade_date: str) -> Optional[str]:
    """返回 trade_date 的前一交易日（YYYYMMDD）；失败返回 None。"""
    try:
        from ..sector.tushare_client import TushareClient, load_token
        client = TushareClient(load_token())
        # 取 trade_date 之前最近 2 个交易日，[0] 是 trade_date 本身或最近日
        dates = client.get_trade_dates("20260101", trade_date, n=2)
        client.close()
        # dates 降序：[trade_date, prev_date, ...]，前一交易日是索引 1
        if len(dates) >= 2:
            return dates[1]
        return None
    except Exception as exc:  # noqa: BLE001
        logger.warning("context: 计算前一交易日失败 trade_date=%s (%s)", trade_date, exc)
        return None


def load_prev_limit(prev_date: str) -> dict[str, int]:
    """加载 prev_date 收盘涨停/跌停到 market_state，并返回 {ts_code: limit_times}。

    优先本地缓存（/nas/qsg_monitor/cache/prev_limit/，仅历史回放用），
    其次 Tushare 远程拉取，失败降级为空。
    """
    from .prev_limit import load_prev_limit_from_cache
    from .tushare_remote import fetch_limit_list

    market_state.prev_limit_up.clear()
    market_state.prev_limit_down.clear()
    prev_up_times: dict[str, int] = {}
    
    # 优先尝试从缓存加载
    try:
        cache_data = load_prev_limit_from_cache(prev_date)
        if cache_data:
            # 缓存数据转换为 market_state 格式
            for ts_code, info in cache_data.items():
                limit_times = info.get('limit_times', 1)
                market_state.prev_limit_up[ts_code] = {
                    'ts_code': ts_code,
                    'limit_times': limit_times,
                    'first_time': info.get('first_time', ''),
                    'last_time': info.get('last_time', ''),
                    'fc_ratio': info.get('fc_ratio', 0.0),
                    'fd_amount': info.get('fd_amount', 0.0),
                }
                prev_up_times[ts_code] = limit_times
            
            logger.info("context: 从缓存加载昨日涨停=%d (prev_date=%s)",
                        len(market_state.prev_limit_up), prev_date)
            return prev_up_times
    except Exception as exc:  # noqa: BLE001
        logger.warning("context: 缓存加载失败(%s)，改为远程拉取", exc)
    
    # 远程拉取（不再依赖本地 tushare_db）
    try:
        rows = fetch_limit_list(prev_date)
        for r in rows:
            if r.get("limit") == "U":
                if r.get("limit_times") is not None:
                    r["limit_times"] = int(r["limit_times"])
                market_state.prev_limit_up[r["ts_code"]] = r
                prev_up_times[r["ts_code"]] = r.get("limit_times") or 1
            elif r.get("limit") == "D":
                market_state.prev_limit_down[r["ts_code"]] = r
        logger.info("context: 昨日涨停=%d 跌停=%d (prev_date=%s)",
                    len(market_state.prev_limit_up), len(market_state.prev_limit_down), prev_date)
    except Exception as exc:  # noqa: BLE001
        logger.warning("context: 加载昨日涨跌停失败 prev_date=%s (%s)", prev_date, exc)
    return prev_up_times


def load_stock_names() -> None:
    """加载全市场股票名称到 market_state（幂等，已加载则跳过）。"""
    if market_state.stock_names:
        return
    from .tushare_remote import fetch_stock_basic

    try:
        rows = fetch_stock_basic()
        market_state.stock_names = {r["ts_code"]: r["name"] for r in rows if r.get("name")}
        logger.info("context: 股票名称字典 %d 条（Tushare 远程）", len(market_state.stock_names))
    except Exception as exc:  # noqa: BLE001
        logger.warning("context: 名称字典加载失败(%s)", exc)


def load_for_trade_date(trade_date: str) -> None:
    """回放某交易日时加载对应上下文：前一交易日的连板集合 + 名称字典 + 题材引擎。

    - 昨日涨停写入 market_state 与 quote_engine（连板判定）。
    - 题材引擎按 trade_date 重建（成分/热度以该日为准）。
    失败均降级，不阻断回放。
    """
    from .. import state as app_state

    load_stock_names()

    prev = prev_trade_date(trade_date)
    if prev:
        # 旧链路仍需要 market_state.prev_limit_up / daily_limit（兼容接口/历史查询）。
        load_prev_limit(prev)
        # 首板/连板状态必须按“回放日的前一交易日”取，不能读最新表（可能是未来数据）。
        # 快路径：stock_last_limit.state_as_of 正好等于 prev → 直接读表；
        # 否则只读回看（含停牌 carry），不写 stock_last_limit。
        try:
            from . import limit_state as limit_state_mod

            table_as_of = limit_state_mod.get_meta(limit_state_mod.META_STATE_AS_OF)
            if table_as_of == prev:
                state_map = limit_state_mod.load_limit_up_map()
                source = "table"
            else:
                state_map = limit_state_mod.build_limit_state_map(prev)
                source = "resolver"
            market_state.prev_limit_state = state_map
            market_state.prev_limit_state_date = prev
            app_state.quote_engine.set_prev_limit_up(
                {code for code, value in state_map.items() if value == 1}
            )
            logger.info(
                "context: 首板/连板状态 as_of=%s 来源=%s 数量=%d 涨停=%d",
                prev,
                source,
                len(state_map),
                sum(1 for value in state_map.values() if value == 1),
            )
        except Exception:  # noqa: BLE001
            logger.exception("context: 首板/连板状态加载失败，按 unknown 处理")
            market_state.prev_limit_state = {}
            market_state.prev_limit_state_date = ""
            try:
                app_state.quote_engine.set_prev_limit_up(set())
            except Exception:  # noqa: BLE001
                pass
        _persist_daily_limit(trade_date)

    _rebuild_sector_engine(trade_date)


def _persist_daily_limit(trade_date: str) -> None:
    """把已加载的昨日涨停按**本交易日**落库（看板历史查询依赖，失败不阻断回放）。"""
    if not market_state.prev_limit_up:
        return
    try:
        from ..persistence.persist_bootstrap import persist_daily_limit

        # prev_limit_up 整体即为「昨日涨停」，缓存路径不带 limit 字段时按 U 补齐
        rows = [{**row, "limit": row.get("limit") or "U"} for row in market_state.prev_limit_up.values()]
        persist_daily_limit(rows, trade_date)
    except Exception as exc:  # noqa: BLE001
        logger.warning("context: 昨日涨跌停落库失败 trade_date=%s (%s)", trade_date, exc)


def _rebuild_sector_engine(today: str) -> None:
    """按指定交易日重建 SectorEngine（题材成分/热度以该日为准）。"""
    from ..sector import state as sector_state
    try:
        from ..sector.tushare_client import TushareClient, load_token
        from ..sector.topic_window import TopicWindow
        from ..sector.hist_cache import HistCache
        from ..sector.engine import SectorEngine
        import os

        token = load_token()
        client = TushareClient(token)
        window_days = int(os.getenv("SECTOR_WINDOW", "3"))
        trade_dates = client.get_trade_dates("20260101", today, n=5)
        if not trade_dates:
            logger.warning("context: 题材重建无交易日 today=%s", today)
            client.close()
            return
        limit_date = trade_dates[1] if len(trade_dates) > 1 else trade_dates[0]
        tw = TopicWindow.build(client, today=today, window_days=window_days)
        hc = HistCache.build(client, trade_dates=trade_dates, limit_date=limit_date)
        fmv = {ts: h.float_mv for ts, h in hc.data.items()}
        client.close()
        sector_state.sector_engine = SectorEngine(topic_window=tw, hist_cache=hc, float_mv_map=fmv)
        logger.info("context: 题材引擎按 %s 重建完成，题材=%d", today, len(tw.topics))
    except Exception as exc:  # noqa: BLE001
        logger.warning("context: 题材引擎重建失败 today=%s (%s)", today, exc)
