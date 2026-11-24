"""Tushare 远程数据源：盘前基准数据的唯一入口。

历史上这些数据靠本地 tushare_db 部署的 HTTP API（``127.0.0.1:8000``）读取，
一旦那个进程没起（或指向了旧库），整条「昨日涨停 → 连板 → 首板/触板 → 打分池」
链路会静默退化为空。现在启动时直接向 Tushare 拉取，结果只放内存
（``market_state``）并落 immutablev2，不再依赖任何本机服务。

接口只做「拉取 + 重试 + 字段裁剪」，不做业务过滤（过滤留在调用方）。
"""

from __future__ import annotations

import logging
import os
import threading
import time

from ..sector.tushare_client import TushareClient, load_token

logger = logging.getLogger(__name__)

#: 昨日涨跌停需要的全部字段（limit_list_d）。
LIMIT_LIST_FIELDS = (
    "trade_date,ts_code,name,close,pct_chg,amount,limit_amount,float_mv,total_mv,"
    "turnover_ratio,fd_amount,first_time,last_time,open_times,up_stat,limit_times,limit"
)
STOCK_BASIC_FIELDS = "ts_code,name,symbol"
THS_LIMIT_FIELDS = "trade_date,ts_code,name,lu_desc,limit_type"
KPL_LIST_FIELDS = "trade_date,ts_code,name,lu_desc,lu_time,last_time"

_RETRIES = max(0, int(os.getenv("QSG_REMOTE_RETRIES", "2")))
_LOCK = threading.Lock()
_CLIENT: TushareClient | None = None


class RemoteTushareError(RuntimeError):
    """远程拉取失败（含重试）。"""


def _client() -> TushareClient:
    """进程内复用一个 HTTP 客户端（token 只读一次）。"""
    global _CLIENT
    with _LOCK:
        if _CLIENT is None:
            _CLIENT = TushareClient(load_token())
        return _CLIENT


def close() -> None:
    global _CLIENT
    with _LOCK:
        if _CLIENT is not None:
            try:
                _CLIENT.close()
            finally:
                _CLIENT = None


def _call(api: str, params: dict, fields: str = "") -> list[dict]:
    last: Exception | None = None
    for attempt in range(_RETRIES + 1):
        try:
            return _client().fetch(api, params, fields)
        except Exception as exc:  # noqa: BLE001 - 统一重试后抛 RemoteTushareError
            last = exc
            if attempt < _RETRIES:
                delay = 0.5 * (attempt + 1)
                logger.warning(
                    "tushare 远程 %s 失败（第 %d 次，%s），%.1fs 后重试",
                    api, attempt + 1, exc, delay,
                )
                time.sleep(delay)
    raise RemoteTushareError(f"Tushare {api} 拉取失败: {last}") from last


def fetch_limit_list(trade_date: str) -> list[dict]:
    """前一交易日的涨跌停列表（limit_list_d，含 limit=U/D 两种）。"""
    return _call("limit_list_d", {"trade_date": trade_date}, LIMIT_LIST_FIELDS)


def fetch_stock_basic() -> list[dict]:
    """全市场正常上市股票（stock_basic）。"""
    return _call("stock_basic", {"list_status": "L"}, STOCK_BASIC_FIELDS)


def fetch_stock_basic_listed() -> list[dict]:
    """全市场当前上市 A 股（含停牌；带 list_date/delist_date）。

    用于 limit_state 初始化：`list_date > as_of` 的股票视为「尚未上市」。
    注意 ``stock_basic`` 默认只返回 ``list_status='L'``，不含已退市股票。
    """
    return _call(
        "stock_basic",
        {"list_status": "L"},
        "ts_code,name,list_date,delist_date",
    )


def fetch_daily_close(trade_date: str) -> list[dict]:
    """某交易日全市场日线收盘与昨收（``daily`` 的 close/pre_close）。

    供看板「昨日池今日」的历史回退使用：一次请求覆盖全市场，比逐股 kline 扫描快。
    """
    return _call("daily", {"trade_date": trade_date}, "ts_code,close,pre_close")


def fetch_daily_codes(trade_date: str) -> list[dict]:
    """某交易日实际有行情的股票（daily）。停牌/未上市股票不会返回。"""
    return _call("daily", {"trade_date": trade_date}, "ts_code")


def fetch_limit_up_codes(trade_date: str) -> list[dict]:
    """某交易日涨跌停列表的 ts_code + limit（limit_list_d）。"""
    return _call("limit_list_d", {"trade_date": trade_date}, "ts_code,limit")


def fetch_trade_dates(start_date: str, end_date: str) -> list[str]:
    """[start_date, end_date] 内的交易日（YYYYMMDD，降序）。"""
    rows = _call(
        "trade_cal",
        {
            "exchange": "SSE",
            "start_date": start_date,
            "end_date": end_date,
            "is_open": "1",
        },
        "cal_date",
    )
    return sorted((str(row["cal_date"]) for row in rows), reverse=True)


def fetch_limit_list_ths(trade_date: str) -> list[dict]:
    """同花顺涨停池（limit_list_ths），用于异动原因 lu_desc。"""
    return _call("limit_list_ths", {"trade_date": trade_date}, THS_LIMIT_FIELDS)


def fetch_kpl_list(trade_date: str) -> list[dict]:
    """开盘啦涨停列表（kpl_list），异动原因的第二数据源。"""
    return _call("kpl_list", {"trade_date": trade_date}, KPL_LIST_FIELDS)


def fetch_ths_index(index_type: str) -> list[dict]:
    """同花顺板块列表（ths_index）；index_type: N=概念，I=行业。"""
    return _call("ths_index", {"type": index_type}, "ts_code,name,type,list_date")


def fetch_ths_members(con_code: str) -> list[dict]:
    """某只股票所属的同花顺板块（ths_member，按成分股反查）。"""
    return _call("ths_member", {"con_code": con_code}, "ts_code,con_code,con_name")
