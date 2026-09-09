"""消费契约层：Qsg_Monitor 服务侧的信号/策略记录（Pydantic v2）。

字段与 qsg-aggregation 的 SignalRecord / StrategyRecord（及 signal_code_spec 的 ScoreValue）对齐。
真实网络传输格式由消费契约层定义，M4 只用内存对象。
"""

from typing import Dict, TYPE_CHECKING

from pydantic import BaseModel, Field


class SignalRecord(BaseModel):
    signal_id: str
    symbol: str
    timestamp: int  # 毫秒 epoch
    score: float
    meta: Dict[str, str] = Field(default_factory=dict)


class StrategyRecord(BaseModel):
    strategy_id: str
    symbol: str
    timestamp: int  # 毫秒 epoch
    score: float
    meta: Dict[str, str] = Field(default_factory=dict)


# 信号与策略记录的统一联合类型
Record = SignalRecord | StrategyRecord

if TYPE_CHECKING:
    from ..quote.models import QuoteAlert

    # bus/SSE 实际承载的消息类型：信号/策略记录 + 三条件命中提示（QuoteAlert）
    BusMessage = Record | QuoteAlert
