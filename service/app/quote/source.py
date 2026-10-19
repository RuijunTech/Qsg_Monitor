"""QuoteSource 抽象接口 + CSV/JSON 行解析。"""

import json
import logging
from abc import ABC, abstractmethod
from typing import AsyncIterator

from pydantic import ValidationError

from .models import QuoteTick

logger = logging.getLogger(__name__)

# i32 委卖/委买量字段：原始协议为 int32，可能为负，口径统一转 uint32（见 parse_tick_row）
_U32_FIELDS = ("bid_v1", "bid_v2", "ask_v1", "ask_v2")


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


def parse_mdbx_line(line: str | bytes) -> QuoteTick | None:
    """解析 quote_live(Rust MDBX reader)输出的 JSON 行 -> QuoteTick。

    字段名与 quote_export 的 CSV 表头完全一致(snake_case)，保证
    实时(MDBX)/回放(CSV)两条消费路径使用同一套字段口径。

    bid_v*/ask_v* 是 i32(可能为负)，与 parse_tick_row 一致做 & 0xFFFFFFFF 转 uint32。

    走 ``model_validate_json``：由 pydantic 的 jiter 直接解析 JSON 并校验，一条 C 路径
    完成“解析 + 构造 + 类型转换”，比 ``json.loads`` + ``QuoteTick(**d)`` 快约 3 倍
    （实测 7.7µs -> 2.7µs/行）。接受 bytes 可省掉调用方一次 ``decode``。
    """
    if not line or (isinstance(line, str) and not line.strip()):
        return None
    try:
        tick = QuoteTick.model_validate_json(line)
    except (ValidationError, ValueError) as exc:
        logger.debug("跳过无法解析的 mdbx tick 行: %s: %.120r", exc, line)
        return None
    # 负的 int32 委量转 uint32（正常行情极少出现，只在这 4 个字段上付一次比较）
    for name in _U32_FIELDS:
        value = getattr(tick, name)
        if value < 0:
            setattr(tick, name, value & 0xFFFFFFFF)
    return tick
