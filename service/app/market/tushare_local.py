"""
tushare_db 本地缓存客户端。

优先查询本地 /srv/tushare_db 部署的 API（127.0.0.1:8000），
本地无数据时自动回源 Tushare（由 tushare_db 服务本身处理）。

使用方式：
    from app.market.tushare_local import query_local

    rows = query_local("limit_list_d", {"trade_date": "20260911", "limit": "U"},
                       fields=["ts_code","name","limit_times","limit","close","first_time"])

注意：
  - 本地 API 在 18:30 后更新当日数据，盘中查询当日数据会回源 Tushare
  - kpl_concept_cons 当日数据在 18:30 后才入库
  - source 字段说明数据来源: "sqlite" = 本地缓存, "tushare" = 直接回源
"""
from __future__ import annotations

import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)

LOCAL_API = "http://127.0.0.1:8000"
_client = httpx.Client(timeout=10.0, base_url=LOCAL_API)


def query_local(
    api_name: str,
    params: dict[str, Any],
    fields: list[str] | None = None,
    timeout: float | None = None,
) -> list[dict]:
    """
    查询 tushare_db 本地 API。

    优先返回 SQLite 本地缓存，本地缺失时自动回源 Tushare。
    失败时抛 RuntimeError。

    Parameters
    ----------
    api_name : str
        Tushare 接口名，如 "limit_list_d"
    params : dict
        查询参数，如 {"trade_date": "20260911", "limit": "U"}
    fields : list[str] | None
        指定返回字段，None 返回全部字段
    timeout : float | None
        单次请求超时（秒）；None 用客户端默认值 10s。

    Returns
    -------
    list[dict]  每行一个 dict
    """
    body: dict[str, Any] = {"params": params}
    # 注意：tushare_db 不支持 fields 参数，只支持 params
    # if fields:
    #     body["fields"] = fields

    try:
        resp = _client.post(f"/v1/query/{api_name}", json=body, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        source = data.get("source", "?")
        count  = data.get("count", 0)
        logger.debug("tushare_local %s count=%d source=%s", api_name, count, source)
        return data.get("data", [])
    except httpx.HTTPError as exc:
        raise RuntimeError(f"tushare_db 本地 API 请求失败: {exc}") from exc


def is_available() -> bool:
    """检查本地 API 是否可用。"""
    try:
        r = _client.get("/healthz", timeout=2.0)
        return r.status_code == 200
    except Exception:  # noqa: BLE001
        return False
