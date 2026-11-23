"""行情领域模型：QuoteTick（快照）、QuoteAlert（命中提示）、AlertKind。"""

from enum import Enum

from pydantic import BaseModel


class AlertKind(str, Enum):
    PCT_CHANGE = "pct_change_8"
    OPEN_BOARD = "open_board"
    CONSECUTIVE = "consecutive_board"


class QuoteTick(BaseModel):
    code: str
    time: str
    price: float
    pre_close: float
    open: float
    high: float
    low: float
    upper_limit: float
    lower_limit: float
    recv_idx: int
    # 累计成交量和成交额（用于计算增量）
    acc_volume: int = 0      # 累计成交量（股）
    acc_turover: float = 0.0 # 累计成交额（元）
    # 买卖一档
    bid_p1: float = 0.0   # 委买价一档
    bid_v1: int   = 0     # 委买量一档（股，非手）
    ask_p1: float = 0.0   # 委卖价一档
    ask_v1: int   = 0     # 委卖量一档（股，非手）
    # 买卖二档（#49 集合竞价挂单强弱）
    bid_p2: float = 0.0   # 委买价二档
    bid_v2: int   = 0     # 委买量二档
    ask_p2: float = 0.0   # 委卖价二档
    ask_v2: int   = 0     # 委卖量二档


class QuoteAlert(BaseModel):
    code: str
    kind: AlertKind
    price: float
    pct: float
    # @deprecated 首板/连板只存二值状态，不再输出板数；保留字段兼容旧前端。
    limit_times: int = 0
    time: str
