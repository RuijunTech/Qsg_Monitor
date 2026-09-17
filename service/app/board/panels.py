"""组装 /board/panels 响应。

看板只做「按契约读取 + 分组 + 装配」：数值列全部来自 columns.py 声明的产出方，
本模块不做任何打分或推算（见 docs/design/board-panels-data-contract.md）。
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

    ``date`` 缺省取**最近有数据的交易日**（``sources.latest_trade_date``）：写入端按
    交易日落库（实盘取 trade_cal 最近交易日、回放取回放日期），读取端缺省必须落在同一个
    键上，否则非交易日会取不到「昨日涨停」，连板/首板分组整体退化。
    """
    trade_date = date or sources.latest_trade_date()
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


# 四价 → 取值字段。收（收盘/最新）与行内「涨幅」列同一个价：live 优先 shm 快照、
# 不可用时回落 stock_status.price（见 sources._build_facts 的盘中来源切换）。
FOUR_PRICE_FIELDS: tuple[tuple[str, str], ...] = (
    ("open_pct", "open"),
    ("high_pct", "high"),
    ("low_pct", "low"),
    ("close_pct", "price"),
)


def _group_ts_codes(tables: dict[str, StrategyTable], table_ids: tuple[str, ...]) -> list[str]:
    """该组可见标的：组内各表 candidates 的 row_id 去重并集（hidden 恒 false，等价可见行）。"""
    codes: dict[str, None] = {}
    for table_id in table_ids:
        for row in tables[table_id].candidates:
            codes.setdefault(str(row["row_id"]), None)
    return list(codes)


def _metrics(facts_by_code: dict[str, BoardFacts], ts_codes: list[str]) -> dict:
    """组级指标：四价相对昨收的等权平均百分比（契约 §3.2）。

    四项逐列独立取有效样本（`pre_close > 0` 且该项价格 `> 0`），某项无有效样本即 None，
    不用其它列兜底。情绪 / 仓位仍无业务口径，恒 None。
    """
    return {
        key: _mean_pct(facts_by_code, ts_codes, field)
        for key, field in FOUR_PRICE_FIELDS
    } | {"emotion": None, "status": "监控中", "position": None}


def _mean_pct(facts_by_code: dict[str, BoardFacts], ts_codes: list[str], field: str) -> float | None:
    """组内标的 (价格 − 昨收) / 昨收 的等权均值（百分比，2 位小数）；无样本 → None。"""
    values: list[float] = []
    for ts_code in ts_codes:
        row = facts_by_code.get(ts_code)
        if row is None:
            continue
        prev_close = row.prev_close
        price = getattr(row, field)
        if prev_close is None or prev_close <= 0 or price is None or price <= 0:
            continue
        values.append((price - prev_close) / prev_close * 100.0)
    return round(sum(values) / len(values), 2) if values else None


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
