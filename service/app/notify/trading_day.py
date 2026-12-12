"""今日是否**应该自动发送**看板邮件：只在股票交易日发。

判据优先级：

1. ``quote.trade_calendar.cached_verdict``：live 启动时（``QuoteControl`` /
   ``SignalIngestManager`` / 看板排除刷新）通常已经判定过今天，命中缓存则零成本；
2. 现查 Tushare ``trade_cal``（``trade_calendar.is_trading_day``）；
3. **查询失败**（无 token / 网络不通）→ 按星期兜底（产品口径 2026-12-12）：
   周一~周五照发、周六周日不发。宁可节假日多发一封空表，也不要交易日漏发。

手动测试发送（``POST /admin/notify/test-send``）**不走这里**，任何日子都直接发。

确定结论按日期记忆；日历查询失败的兜底结论**不记忆**（下一轮重试网络）。
"""

from __future__ import annotations

import logging
from datetime import datetime

from ..board.sources import today as board_today
from ..quote import trade_calendar

logger = logging.getLogger(__name__)

#: 确定结论缓存 {date: (should_send, 原因)}。
_verdicts: dict[str, tuple[bool, str]] = {}


def _weekday(date: str) -> int | None:
    """``YYYYMMDD`` → ``0=周一 … 6=周日``；非法日期返回 None。"""
    try:
        return datetime.strptime(date, "%Y%m%d").weekday()
    except (TypeError, ValueError):
        return None


def _evaluate(date: str) -> tuple[bool, str, bool]:
    """``(是否发送, 原因, 是否确定结论)``。"""
    verdict = trade_calendar.cached_verdict(date)
    if verdict is not None:
        return verdict, "交易日历（启动时已判定）", True
    try:
        verdict = trade_calendar.is_trading_day(date)
        return verdict, "trade_cal", True
    except Exception as exc:  # noqa: BLE001 - 日历不可用 → 按星期兜底
        weekday = _weekday(date)
        if weekday is None:
            logger.error("notify: 交易日历查询失败（%s），且日期非法 %r，按非交易日处理", exc, date)
            return False, "日历查询失败且日期非法", True
        should = weekday < 5
        logger.warning(
            "notify: 交易日历查询失败（%s），按星期兜底：%s 是%s → %s",
            exc, date, "工作日" if should else "周末", "发送" if should else "不发送",
        )
        return should, f"日历查询失败，按星期兜底（{'工作日' if should else '周末'}）", False


def should_send(date: str | None = None) -> tuple[bool, str]:
    """``(是否发送, 原因)``；原因只用于日志/排障。"""
    date = (date or board_today()).strip()
    cached = _verdicts.get(date)
    if cached is not None:
        return cached
    verdict, reason, definitive = _evaluate(date)
    if definitive:
        _verdicts[date] = (verdict, reason)
    return verdict, reason


def reset_cache() -> None:
    """清空判定缓存（仅测试/联调用）。"""
    _verdicts.clear()
