"""订阅模型（Pydantic v2）。

订阅 = 信号/策略接收范围，主订阅单位是"信号类型 + 参数阈值"，可选叠加标的池过滤。
"""

from typing import List, Literal, Optional, Set
from uuid import UUID, uuid4

from pydantic import BaseModel, Field


class SubscriptionFilter(BaseModel):
    """过滤条件。所有非 None 字段之间是 AND；每个白名单内部是 OR。"""

    signal_ids: Optional[List[str]] = None  # None = 不限
    strategy_ids: Optional[List[str]] = None
    symbols: Optional[List[str]] = None  # 标的池叠加过滤，None = 全市场
    min_score: Optional[float] = None  # score >= min_score 才通过
    record_kinds: Set[Literal["signal", "strategy"]] = Field(
        default_factory=lambda: {"signal", "strategy"}
    )


class Subscription(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    tenant_id: str
    user_id: str
    name: str
    filter: SubscriptionFilter
