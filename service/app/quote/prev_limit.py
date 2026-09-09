"""昨日涨停集合 provider：从 Tushare limit_list_d 提取 ts_code -> 连板天数。

连板判定依赖此集合。查询失败时降级为空 dict（连板不命中），不阻断主流程。
"""

import logging

from ..datasources import tushare

logger = logging.getLogger(__name__)


def build_prev_limit_up(rows: list[dict]) -> dict[str, int]:
    """过滤 limit=='U' 的行，返回 ts_code -> limit_times（缺省 1）。"""
    result: dict[str, int] = {}
    for row in rows:
        if row.get("limit") != "U":
            continue
        ts_code = row.get("ts_code")
        if not ts_code:
            continue
        times = row.get("limit_times")
        result[ts_code] = int(times) if times is not None else 1
    return result


def load_prev_limit_up(trade_date: str) -> dict[str, int]:
    """查昨日涨停股。异常降级为空 dict。trade_date 形如 '20260908'。"""
    try:
        rows = tushare.query("limit_list_d", {"trade_date": trade_date, "limit": "U"})
    except Exception as exc:  # noqa: BLE001
        logger.warning("load_prev_limit_up 失败(%s)，连板降级为不命中: %s", trade_date, exc)
        return {}
    return build_prev_limit_up(rows)
