"""实时 JSON 流源：连 51567，逐行消费，只取 tick。

order 行有两个 type 键，必须先正则取第一个判类别（见 LOCAL_JSON_FEED.md）。
"""

import asyncio
import json
import logging
import re
from typing import AsyncIterator

from .models import QuoteTick
from .source import QuoteSource

logger = logging.getLogger(__name__)

CATEGORY_PATTERN = re.compile(r'^\{"type":"(tick|order|index)"')


def parse_tick_line(line: str) -> QuoteTick | None:
    """解析一行 JSON 行情，仅返回 tick；非 tick/非法返回 None。"""
    match = CATEGORY_PATTERN.match(line)
    if match is None or match.group(1) != "tick":
        return None
    try:
        data = json.loads(line)
        
        # 临时调试：记录前5个 tick 的原始数据以确认字段名
        if not hasattr(parse_tick_line, '_sample_logged'):
            parse_tick_line._sample_logged = 0
        if parse_tick_line._sample_logged < 5:
            logger.info("🔍 实时 tick 样本 #%d: %s", parse_tick_line._sample_logged + 1, line[:500])
            parse_tick_line._sample_logged += 1
        return QuoteTick(
            code=data["code"],
            time=data["time"],
            price=float(data["price"]),
            pre_close=float(data["preClose"]),
            open=float(data["open"]),
            high=float(data["high"]),
            low=float(data["low"]),
            upper_limit=float(data["upLimit"]),
            lower_limit=float(data["downLimit"]),
            recv_idx=int(data["recvIdx"]),
            # 买卖一档 —— JSON 字段名待明日开盘用实际 tick 验证
            # 候选字段名：bidP1/bidV1/askP1/askV1 或 bid_p1/bid_v1/ask_p1/ask_v1
            bid_p1=float(data.get("bidP1") or data.get("bid_p1") or 0),
            bid_v1=int(float(data.get("bidV1") or data.get("bid_v1") or 0)),
            ask_p1=float(data.get("askP1") or data.get("ask_p1") or 0),
            ask_v1=int(float(data.get("askV1") or data.get("ask_v1") or 0)),
        )
    except (json.JSONDecodeError, KeyError, ValueError, TypeError) as exc:
        logger.debug("跳过无法解析的 tick 行: %s: %.120r", exc, line)
        return None


class LiveJsonQuoteSource(QuoteSource):
    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 51567,
        retry_delay: float = 5.0,
    ):
        self._host = host
        self._port = port
        self._retry_delay = retry_delay

    async def stream(self) -> AsyncIterator[QuoteTick]:  # type: ignore[override]
        """持续连接 51567，自动断线重连；只 yield tick 快照。"""
        while True:
            try:
                reader, writer = await asyncio.open_connection(self._host, self._port)
                logger.info("live_json: 已连接 %s:%s", self._host, self._port)
                try:
                    while True:
                        raw = await reader.readline()
                        if not raw:
                            logger.warning("live_json: 连接关闭，%.1fs 后重连", self._retry_delay)
                            break
                        tick = parse_tick_line(raw.decode("utf-8", "replace").rstrip("\n"))
                        if tick is not None:
                            yield tick
                finally:
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception:  # noqa: BLE001
                        pass
            except OSError as exc:
                logger.warning("live_json: 连接失败(%s)，%.1fs 后重试", exc, self._retry_delay)
            await asyncio.sleep(self._retry_delay)
