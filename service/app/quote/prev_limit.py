"""昨日涨停集合 provider：从 Tushare limit_list_d 提取 ts_code -> 连板天数。

数据来源：直接调用 Tushare HTTP API（https://api.tushare.pro），
需要环境变量 TUSHARE_TOKEN。查询失败时降级为空 dict（连板不命中），不阻断主流程。
"""

import logging
import os

import httpx

logger = logging.getLogger(__name__)

TUSHARE_API_URL = "https://api.tushare.pro"
_FIELDS = "ts_code,trade_date,limit_times,limit"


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


def _fetch_limit_list_d(trade_date: str, token: str) -> list[dict]:
    """直接调 Tushare HTTP API，返回 list[dict]。"""
    payload = {
        "api_name": "limit_list_d",
        "token": token,
        "params": {"trade_date": trade_date, "limit_type": "U"},
        "fields": _FIELDS,
    }
    resp = httpx.post(TUSHARE_API_URL, json=payload, timeout=15)
    resp.raise_for_status()
    body = resp.json()
    if body.get("code") != 0:
        raise RuntimeError(f"Tushare API 错误: code={body.get('code')} msg={body.get('msg')}")
    data = body["data"]
    fields = data["fields"]
    return [dict(zip(fields, row)) for row in data["items"]]


def load_prev_limit_up(trade_date: str) -> dict[str, int]:
    """查昨日涨停股。异常降级为空 dict。trade_date 形如 '20260908'。

    Token 优先读环境变量 TUSHARE_TOKEN，其次读 ~/.tushare_token（TOKEN=xxx 格式）。
    """
    token = os.getenv("TUSHARE_TOKEN", "").strip()
    if not token:
        token_file = os.path.expanduser("~/.tushare_token")
        try:
            for line in open(token_file).read().splitlines():
                if line.startswith("TOKEN="):
                    token = line[6:].strip()
                    break
        except OSError:
            pass
    if not token:
        logger.warning("load_prev_limit_up: 未找到 TUSHARE_TOKEN，连板降级为不命中")
        return {}
    try:
        rows = _fetch_limit_list_d(trade_date, token)
        logger.info("load_prev_limit_up: %s 涨停 %d 只", trade_date, len(rows))
    except Exception as exc:  # noqa: BLE001
        logger.warning("load_prev_limit_up 失败(%s)，连板降级为不命中: %s", trade_date, exc)
        return {}
    return build_prev_limit_up(rows)
