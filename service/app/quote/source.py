"""QuoteSource 抽象接口 + CSV 行解析。"""

from abc import ABC, abstractmethod
from typing import AsyncIterator

from .models import QuoteTick


def parse_tick_row(row: dict[str, str]) -> QuoteTick | None:
    """把 quote_export tick CSV 的一行（dict）转成 QuoteTick，只取所需列。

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
    )


class QuoteSource(ABC):
    @abstractmethod
    def stream(self) -> AsyncIterator[QuoteTick]:
        """异步产出 QuoteTick。"""
        raise NotImplementedError
