"""6 张策略表的标的池规则与行组装。

6 张表是展示 / 归属池，不再等价于 6 个打分策略；当前 score / seal_prob 读取
当前生效打分链路（runner / in_process）。本模块负责池规则，规则集中在此处、常量可配、
且不产出任何数值列。见 docs/design/board/board-contract.md §3。
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable

from .models import StrategyTable
from .sources import BoardFacts

# 容量模式阈值（可配置；业务口径确认后只改这里）
CAPACITY_FLOAT_MV = float(os.getenv("BOARD_CAPACITY_FLOAT_MV", "5e9"))  # 50 亿元
CAPACITY_AMOUNT = float(os.getenv("BOARD_CAPACITY_AMOUNT", "5e8"))  # 5 亿元


def _auction_at_limit(facts: BoardFacts) -> bool:
    """09:25 竞价价触及涨停价（竞价表口径，同源 auction_limit）。

    涨停价取 auction_limit 同行的 upper_limit：与 bid_p 同一时刻、同一来源，
    历史日期不依赖盘中快照 / stock_status（否则竞价涨停但全天未封板的票取不到涨停价）。
    """
    price = facts.auction_price
    upper = facts.auction_upper_limit
    return bool(price and price > 0 and upper and price >= upper)


@dataclass(frozen=True)
class StrategyTableSpec:
    """单张策略表：表 id 即策略 id，picks 为池规则。"""

    id: str
    name: str
    picks: Callable[[BoardFacts], bool]
    time_source: str  # "auction"（竞价快照时间）| "seal"（首封/首触时间）


STRATEGY_TABLES: tuple[StrategyTableSpec, ...] = (
    StrategyTableSpec("first_board_auction", "首板竞价01", lambda f: f.prev_limit_times == 0 and _auction_at_limit(f), "auction"),
    StrategyTableSpec("first_board_intraday", "首板盘中03", lambda f: f.prev_limit_times == 0 and f.is_touched, "seal"),
    StrategyTableSpec("consecutive_auction", "连板竞价05", lambda f: f.prev_limit_times >= 1 and _auction_at_limit(f), "auction"),
    StrategyTableSpec("consecutive_intraday", "连板盘中06", lambda f: f.prev_limit_times >= 1 and f.is_touched, "seal"),
    StrategyTableSpec("tipping_mode", "翘板模式04", lambda f: f.is_touched and not f.is_sealed, "seal"),
    StrategyTableSpec(
        "capacity_mode",
        "容量模式02",
        lambda f: bool((f.float_mv and f.float_mv >= CAPACITY_FLOAT_MV) or (f.amount and f.amount >= CAPACITY_AMOUNT)),
        "seal",
    ),
)

# GROUP_LAYOUT（见下）必须覆盖全部 STRATEGY_TABLES 表 id
EXPECTED_TABLE_IDS: tuple[str, ...] = tuple(spec.id for spec in STRATEGY_TABLES)

# 分组布局：(组 id, 组名, 副标题, 表 id 列表) —— 表 id 即策略 id。
# 消费方：``_snapshot_common.envelope``（board SSE 组装）。覆盖全部 6 张策略表 + 固定来源表。
GROUP_LAYOUT: tuple[tuple[str, str, str, tuple[str, ...]], ...] = (
    # 固定来源分区：单表整行展示，无池规则 / 无展示门槛（数据由 monitor 拉取后写入 user_strategy_snapshot，待接口）。
    # 展示顺序：用户策略组固定放在首板组之前。
    ("user_strategy", "用户策略组", "固定来源", ("user_strategy",)),
    ("first", "首板组", "竞价+盘中", ("first_board_auction", "first_board_intraday")),
    ("consecutive", "连板组", "竞价+盘中", ("consecutive_auction", "consecutive_intraday")),
    ("capacity", "容量组", "翘板+容量", ("tipping_mode", "capacity_mode")),
)

# 固定来源表（不在 STRATEGY_TABLES 里，无池规则）：表 id → 展示名。
# 消费方：``_snapshot_common.strategy_table``。
FIXED_TABLE_NAMES: dict[str, str] = {"user_strategy": "用户策略"}

NEWS_GROUP = ("news", "资讯组", "资讯+补充")


def build_tables(facts: list[BoardFacts]) -> list[StrategyTable]:
    """按池规则把标的分配到 6 张表（保持 STRATEGY_TABLES 顺序）。"""
    tables: list[StrategyTable] = []
    for spec in STRATEGY_TABLES:
        selected = [item for item in facts if spec.picks(item)]
        tables.append(
            StrategyTable(
                id=spec.id,
                name=spec.name,
                sealed=sum(1 for item in selected if item.is_sealed),
                candidates=[build_row(item, spec) for item in selected],
            )
        )
    return tables


def build_row(facts: BoardFacts, spec: StrategyTableSpec) -> dict[str, Any]:
    """把事实装配成一行 13 列（每列来源见 columns.py）。"""
    # 打分按 (trade_date, ts_code) + 当前生效链路匹配，6 张表共用。
    score = facts.strategy_scores
    # 竞价表在盘中数据到达前用同源的竞价涨幅（09:25 竞价快照产出，非推算）
    pct_chg = facts.pct_chg if facts.pct_chg is not None else (facts.auction_pct if spec.time_source == "auction" else None)
    return {
        "row_id": facts.ts_code,
        "time": _row_time(facts, spec),
        "topics": list(facts.topics),
        "reason": facts.reason,
        "news": facts.news,
        "code": facts.code,
        "name": facts.name,
        "pct_chg": pct_chg,
        "score": score.get("score"),
        "seal_prob": score.get("seal_prob"),
        "amount": facts.amount,
        "float_mv": facts.float_mv,
        "price": facts.price,
        "auction_pct": facts.auction_pct,
        "auction_amount": facts.auction_amount,
        # 行级隐藏标记：产出方待定（策略/人工屏蔽），当前恒 false，前端「隐藏记录」开关
        # 因此筛不掉任何行（契约 §3「响应信封与非列字段」）。
        "hidden": False,
    }


def _row_time(facts: BoardFacts, spec: StrategyTableSpec) -> str | None:
    """时间列：竞价表取 09:25 竞价快照时间，盘中表取首封时间（优先）/首触时间。"""
    if spec.time_source == "auction":
        return facts.auction_time
    return facts.first_seal_time or facts.first_touch_time or None
