"""交易日历：live 自动启动的「今天是否交易日」判定。

为什么需要：当日 MDBX 库 09:15 才由 quote_server 创建，而后端 09:00 启动。
非交易日不进入门闩等待（决定 1）；日历查询失败按「报错退出整个进程」处理
（Q1 甲）。

数据来源：复用既有 Tushare ``trade_cal``（``app/sector/tushare_client``），
不新增依赖 —— ``app/main.py`` 的启动路径本来就会调它算前一交易日。
判定口径也一致：``dates[0] == 今天`` ⟺ 今天是交易日。

跨日：本期不处理（Q5），判定按进程启动的那一刻缓存。
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_TZ = ZoneInfo("Asia/Shanghai")

# 测试/联调注入点：覆盖「今天」（YYYYMMDD）。生产环境不要设置。
TRADE_DATE_OVERRIDE = os.getenv("QUOTE_TRADE_DATE", "").strip()

# 判定缓存：{date: bool}
_verdicts: dict[str, bool] = {}


class TradingCalendarError(RuntimeError):
    """交易日历查询失败（调用方按 Q1 语义退出进程）。"""


def today_str() -> str:
    """当前「今天」字符串（Asia/Shanghai）；``QUOTE_TRADE_DATE`` 可覆盖。"""
    if TRADE_DATE_OVERRIDE:
        return TRADE_DATE_OVERRIDE
    return datetime.now(_TZ).strftime("%Y%m%d")


def fetch_is_trading_day(date: str) -> bool:
    """远端查询 ``date`` 是否交易日；任何失败包成 TradingCalendarError。"""
    from ..sector.tushare_client import TushareClient, load_token

    try:
        client = TushareClient(load_token())
        try:
            # dates 降序：[date, prev, ...]；date 本身是交易日时 dates[0] == date
            dates = client.get_trade_dates("20260101", date, n=2)
        finally:
            client.close()
    except Exception as exc:  # noqa: BLE001
        raise TradingCalendarError(f"trade_cal 查询失败 date={date}: {exc}") from exc
    return bool(dates) and dates[0] == date


def is_trading_day(date: str, *, refresh: bool = False) -> bool:
    """带缓存的交易日判定；查询失败抛 TradingCalendarError。"""
    if refresh or date not in _verdicts:
        _verdicts[date] = fetch_is_trading_day(date)
    return _verdicts[date]


def cached_verdict(date: str) -> bool | None:
    """已缓存的判定结果；未判定过返回 None（消费端不查询、不阻塞）。"""
    return _verdicts.get(date)


def resolve_trade_date(strict: bool = True) -> str | None:
    """live 启动用的交易日解析（带缓存）。

    - 交易日 → 返回日期
    - 非交易日 → None（决定 1：不进入等待）
    - 查询失败：``strict=True`` → 退出整个进程（Q1 甲）；
      ``strict=False`` → 记 WARNING 并保守按交易日返回（继续等门闩）

    SignalIngestManager 走 ``strict=False``：即使它先于 QuoteControl 执行、
    远端日历瞬时不可用，也不会先把进程弄死；真正的退出语义由 QuoteControl
    的 live 路径（strict=True）在同一份缓存上兑现。
    """
    date = today_str()
    verdict = cached_verdict(date)
    if verdict is None:
        try:
            verdict = is_trading_day(date)
        except TradingCalendarError as exc:
            if strict:
                logger.critical("交易日历不可用，按 Q1 语义退出进程：%s", exc)
                logging.shutdown()
                os._exit(1)
            logger.warning("交易日历不可用（%s），保守按交易日处理，继续等门闩", exc)
            return date

    if not verdict:
        logger.info("交易日历：%s 非交易日，live 链路不启动（决定 1）", date)
        return None
    logger.info("交易日历：%s 是交易日，live 链路等待当日 MDBX 门闩", date)
    return date


def live_trade_date_or_die() -> str | None:
    """live 自动启动的唯一入口：非交易日 → None；查询失败 → 退出进程（Q1 甲）。"""
    return resolve_trade_date(strict=True)


def reset_cache() -> None:
    """清空判定缓存（仅测试/联调用）。"""
    _verdicts.clear()
