"""市场仓位建议（外部 ``market-timing-with-ai`` 服务）。

数据源：``GET {MARKET_TIMING_BASE_URL}/market/position-advice?trade_date=YYYY-MM-DD&limit=N``
返回 ``items[].base_position``（0~1 小数，按指数一只一行），取**算术平均**后换算成百分比
并保留两位小数，供看板头部展示「仓位 x.xx%」。

约定：

- ``trade_date`` 接受 ``YYYYMMDD`` 或 ``YYYY-MM-DD``，转发给上游统一用带横线格式；
- 上游可能因当日无数据回退到上一交易日（顶层 ``trade_date`` 与 ``requested_trade_date``
  不同），结果里原样透出，不阻断展示；
- 失败（超时/非 2xx/解析异常/无有效值）不抛异常：``position_pct=None`` + ``error``，
  看板只隐藏该徽标；
- 短缓存（默认 60s，``MARKET_TIMING_CACHE_S``）避免多端刷新压上游。
"""

from __future__ import annotations

import logging
import math
import os
import threading
import time
from decimal import Decimal, ROUND_HALF_UP
from typing import Any

import httpx

logger = logging.getLogger(__name__)

BASE_URL = os.getenv("MARKET_TIMING_BASE_URL", "http://39.101.1.234:7002").rstrip("/")
TIMEOUT_S = float(os.getenv("MARKET_TIMING_TIMEOUT_S", "20"))
CACHE_TTL_S = float(os.getenv("MARKET_TIMING_CACHE_S", "60"))
# 失败结果缓存更短，便于上游恢复后快速回显（无需等满 CACHE_TTL_S）。
ERROR_CACHE_TTL_S = min(CACHE_TTL_S, 15.0)

_lock = threading.Lock()
# key -> (expires_at_monotonic, result)
_cache: dict[tuple[str, int], tuple[float, dict[str, Any]]] = {}
# key -> 最近一次成功结果：上游瞬时超时/ 5xx 时回显旧值（stale=true），不让徽标闪没。
_last_good: dict[tuple[str, int], dict[str, Any]] = {}


def _dashed(trade_date: str) -> str:
    """``20261106`` / ``2026-11-06`` → ``2026-11-06``；无法识别时原样返回。"""
    text = (trade_date or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def _round2(value: float) -> float:
    """四舍五入到两位小数（Decimal HALF_UP，避免 round() 的银行家舍入）。"""
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _mean_base_position(items: Any) -> tuple[float, int] | None:
    """items[].base_position 的算术平均；无有效值返回 None。"""
    if not isinstance(items, list):
        return None
    values: list[float] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        try:
            value = float(item.get("base_position"))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            values.append(value)
    if not values:
        return None
    return sum(values) / len(values), len(values)


def _fetch(trade_date: str, limit: int) -> dict[str, Any]:
    url = f"{BASE_URL}/market/position-advice"
    params = {"trade_date": _dashed(trade_date), "limit": limit}
    resp = httpx.get(url, params=params, timeout=TIMEOUT_S)
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict):
        raise ValueError("上游响应不是 JSON 对象")
    return payload


def get_position_advice(trade_date: str, limit: int = 20) -> dict[str, Any]:
    """返回 ``{requested_trade_date, trade_date, count, avg_base_position, position_pct, ...}``。"""
    requested = _dashed(trade_date)
    limit = max(1, min(int(limit or 20), 500))
    key = (requested, limit)

    now = time.monotonic()
    with _lock:
        cached = _cache.get(key)
        if cached and now < cached[0]:
            return dict(cached[1])

    result: dict[str, Any] = {
        "requested_trade_date": requested,
        "trade_date": None,
        "count": 0,
        "avg_base_position": None,
        "position_pct": None,
        "source": BASE_URL,
    }
    try:
        payload = _fetch(requested, limit)
        mean = _mean_base_position(payload.get("items"))
        if mean is None:
            result["error"] = "上游无有效 base_position"
        else:
            avg, count = mean
            avg_2dp = _round2(avg)  # 平均值保留两位小数（如 0.079205 → 0.08）
            result.update(
                trade_date=payload.get("trade_date"),
                count=count,
                avg_base_position=avg_2dp,
                position_pct=round(avg_2dp * 100.0, 2),
            )
    except Exception as exc:  # noqa: BLE001 - 外部依赖失败不影响看板
        logger.warning("position-advice: 拉取失败 %s (%s)", requested, exc)
        result["error"] = f"{type(exc).__name__}: {exc}"

    with _lock:
        if result.get("position_pct") is not None:
            _last_good[key] = dict(result)
        elif _last_good.get(key):
            # 上游瞬时失败：回显最近一次成功值（stale），避免徽标消失
            result = {**_last_good[key], "error": result.get("error", ""), "stale": True}
        ttl = (
            CACHE_TTL_S
            if result.get("position_pct") is not None and not result.get("stale")
            else ERROR_CACHE_TTL_S
        )
        _cache[key] = (now + ttl, dict(result))
        # 只保留少量键，避免按日期无限增长
        if len(_cache) > 32:
            oldest = min(_cache, key=lambda k: _cache[k][0])
            _cache.pop(oldest, None)
            _last_good.pop(oldest, None)
    return result


def clear_cache() -> None:
    """清空缓存（测试用）。"""
    with _lock:
        _cache.clear()
        _last_good.clear()
