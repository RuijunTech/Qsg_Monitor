"""QuoteSource 抽象接口 + CSV 行解析。"""

from abc import ABC, abstractmethod
from typing import AsyncIterator

from .models import QuoteTick


def parse_tick_row(row: dict[str, str]) -> QuoteTick | None:
    """把 quote_export tick CSV 的一行（dict）转成 QuoteTick。

    quote_export 每 50000 行重复插入一次列头；遇到列头行（price=='price'）返回 None。
    """
    if row.get("price") == "price":
        return None
    return QuoteTick(
        code=row["code"],
        time=row["time"],
        price=float(row["price"]),
        pre_close=float(row["pre_close"]),
        open=float(row["open"]),
        high=float(row["high"]),
        low=float(row["low"]),
        upper_limit=float(row["upper_limit"]),
        lower_limit=float(row["lower_limit"]),
        recv_idx=int(row["recv_idx"]),
        acc_volume=int(row.get("acc_volume") or 0),
        acc_turover=float(row.get("acc_turover") or 0),
        bid_p1=float(row.get("bid_p1") or 0),
        bid_v1=int(float(row.get("bid_v1") or 0)) & 0xFFFFFFFF,  # int32→uint32
        ask_p1=float(row.get("ask_p1") or 0),
        ask_v1=int(float(row.get("ask_v1") or 0)) & 0xFFFFFFFF,  # int32→uint32
        bid_p2=float(row.get("bid_p2") or 0),  # #49 集合竞价挂单强弱
        bid_v2=int(float(row.get("bid_v2") or 0)) & 0xFFFFFFFF,
        ask_p2=float(row.get("ask_p2") or 0),
        ask_v2=int(float(row.get("ask_v2") or 0)) & 0xFFFFFFFF,
    )


class QuoteSource(ABC):
    @abstractmethod
    def stream(self) -> AsyncIterator[QuoteTick]:
        """异步产出 QuoteTick。"""
        raise NotImplementedError
