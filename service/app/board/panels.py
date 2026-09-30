"""组装 /board/panels 响应。

看板只做「按契约读取 + 分组 + 装配」：数值列全部来自 columns.py 声明的产出方，
本模块不做任何打分或推算（见 docs/design/board/board-contract.md）。
"""
from __future__ import annotations

from . import groups, sources
from .models import StrategyTable
from .sources import BoardFacts

# 分组布局：(组 id, 组名, 副标题, 表 id 列表) —— 表 id 即策略 id
GROUP_LAYOUT: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    ("first", "首板组", "竞价+盘中", ("first_board_auction", "first_board_intraday")),
    ("consecutive", "连板组", "竞价+盘中", ("consecutive_auction", "consecutive_intraday")),
    ("capacity", "容量组", "翘板+容量", ("tipping_mode", "capacity_mode")),
)

NEWS_GROUP = ("news", "资讯组", "资讯+补充")


def build_panels(date: str | None = None) -> dict:
    """读取指定交易日的看板数据并组装响应。

    ``date`` 缺省取**日历今日**（``sources.panels_trade_date``）：只显示当日数据，
    当日无数据（盘前/非交易日）时各表为空，不回落到上一交易日；历史日期需显式传 ``?date=``。
    """
    trade_date = date or sources.panels_trade_date()
    facts = sources.collect(trade_date)
    return build_from_facts(facts, trade_date)


def build_from_facts(facts: list[BoardFacts], date: str) -> dict:
    """从已采集的事实组装响应（供回放/测试直接注入，不触碰任何数据源）。"""
    tables = {table.id: table for table in groups.build_tables(facts)}
    for table_id in groups.EXPECTED_TABLE_IDS:
        if table_id not in tables:
            raise RuntimeError(f"策略表 {table_id} 未在 groups.STRATEGY_TABLES 中定义")
    facts_by_code = {item.ts_code: item for item in facts}

    panels = [
        {
            "id": group_id,
            "name": group_name,
            "subtitle": subtitle,
            "tables": [tables[table_id].as_dict() for table_id in table_ids],
            "metrics": _metrics(facts_by_code, _group_ts_codes(tables, table_ids)),
        }
        for group_id, group_name, subtitle, table_ids in GROUP_LAYOUT
    ]
    panels.append(_news_group(tables, facts, facts_by_code))
    market_time = _market_time(facts)
    return {
        "date": date,
        "market_time": market_time,
        "session": _session(market_time),
        "groups": panels,
    }


def _news_group(
    tables: dict[str, StrategyTable], facts: list[BoardFacts], facts_by_code: dict[str, BoardFacts]
) -> dict:
    """资讯补充表：有事件/题材的标的去重（同一标的只出现一次）。"""
    with_events: dict[str, dict] = {}
    for facts_row in facts:
        if facts_row.news or facts_row.reason or facts_row.topics:
            with_events.setdefault(facts_row.ts_code, _row_from(facts_row, tables))
    rows = list(with_events.values())
    return {
        "id": NEWS_GROUP[0],
        "name": NEWS_GROUP[1],
        "subtitle": NEWS_GROUP[2],
        "tables": [
            {
                "id": "news_supplement",
                "name": "资讯补充",
                "subtitle": "",
                "seal_rate": None,
                "count": len(rows),
                "rows": rows,
            }
        ],
        "metrics": _metrics(facts_by_code, list(with_events)),
        "note": "",
    }


def _row_from(facts: BoardFacts, tables: dict[str, StrategyTable]) -> dict:
    """资讯行取该标的在任一策略表中的行（字段同 13 列契约）。"""
    for table in tables.values():
        for row in table.candidates:
            if row["row_id"] == facts.ts_code:
                return dict(row)
    return groups.build_row(facts, groups.STRATEGY_TABLES[0])


# 四价与「收」的取值字段已移至 sources.FOUR_PRICE_FIELDS（组级指标口径统一由 sources.group_metrics 负责）。


def _group_ts_codes(tables: dict[str, StrategyTable], table_ids: tuple[str, ...]) -> list[str]:
    """该组可见标的：组内各表 candidates 的 row_id 去重并集（hidden 恒 false，等价可见行）。"""
    codes: dict[str, None] = {}
    for table_id in table_ids:
        for row in tables[table_id].candidates:
            codes.setdefault(str(row["row_id"]), None)
    return list(codes)


def _metrics(facts_by_code: dict[str, BoardFacts], ts_codes: list[str]) -> dict:
    """组级指标：四价相对昨收的等权平均百分比（契约 §3.2）。

    facts 的 open/high/low/pre_close 已由 ``sources.collect`` 按统一口径填好
    （当日内存 tick 快照优先 → stock_status 回落），这里只做等权平均，口径实现见
    ``sources.group_metrics``；情绪 / 仓位仍无业务口径，恒 None。
    """
    day_prices = {
        ts_code: {
            "open": row.open,
            "high": row.high,
            "low": row.low,
            "pre_close": row.prev_close,
        }
        for ts_code, row in facts_by_code.items()
    }
    close_prices = {ts_code: row.price for ts_code, row in facts_by_code.items()}
    return sources.group_metrics(ts_codes, day_prices, close_prices)


def _market_time(facts: list[BoardFacts]) -> str:
    """市场时间 = 本次全部事实里最大的时间（首封 / 首触 / 竞价，契约 §3.2）。

    三个来源都要参与取最大，不能退化成 `首封 or 竞价` 的二选一：只触板未封板的标的
    没有首封时间，其首触时间同样代表市场已推进到的那一刻。
    """
    times = [
        value
        for row in facts
        for value in (row.first_seal_time, row.first_touch_time, row.auction_time)
        if value
    ]
    return max(times) if times else ""


def _session(market_time: str) -> str:
    """交易时段：按**当日已收录数据的时间**推导。

    不能用墙钟——查询历史日期时墙钟反映的是今天所处的时段，与页面数据不符。
    """
    if not market_time:
        return "无数据"
    if market_time < "09:30:00":
        return "集合竞价"
    if market_time < "11:30:00":
        return "盘中"
    if market_time < "13:00:00":
        return "午间休市"
    if market_time < "15:00:00":
        return "盘中"
    return "收盘"
