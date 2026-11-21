"""看板头部「仓位」：外部 ``market-timing-with-ai`` 的择时方案仓位快照。

数据源：``GET {MARKET_TIMING_BASE_URL}/market/scheme-positions?trade_date=YYYY-MM-DD``
（公开接口、无需 token），返回 **内置方案 + 最新的用户方案**，每项带各指数仓位。

看板口径（见 ``docs/design/board/board-contract.md`` §6.13）：

- 常驻 4 个内置方案（短名：均衡 / 技术 / 均线 / 保守）；
- 第 5 个 = ``updated_at`` 最新的用户方案（没有则隐藏）；
- 其余用户方案进下拉，**用户方案总展示上限 10 个**（1 常驻 + 9 下拉）；
- 每方案 `position_pct = round(6 个指数仓位均值 × 100)`；
- 方案名超过 10 个字截断为 ``前 10 字 + …``（全名留给 tooltip）；
- 上游失败：首次失败 → 空列表 + ``error``（前端隐藏整块）；有旧值 → ``stale=True`` 回显旧值。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any

import httpx

logger = logging.getLogger(__name__)

BASE_URL = os.getenv("MARKET_TIMING_BASE_URL", "http://39.101.1.234:7002").rstrip("/")
TIMEOUT_S = float(os.getenv("MARKET_TIMING_TIMEOUT_S", "20"))
CACHE_TTL_S = float(os.getenv("MARKET_TIMING_CACHE_S", "60"))
# 失败结果缓存更短，便于上游恢复后快速回显。
ERROR_CACHE_TTL_S = min(CACHE_TTL_S, 15.0)

# 用户方案总展示上限 = 1 个常驻 + (N-1) 个下拉；默认 10。
USER_SCHEMES_LIMIT = max(1, min(int(os.getenv("MARKET_TIMING_USER_SCHEMES_LIMIT", "10")), 50))

# 内置方案短名（前端徽标用）；上游新增的内置方案按名称截断兜底。
BUILTIN_SHORT_NAMES: dict[str, str] = {
    "balanced": "均衡",
    "technical": "技术",
    "ma_system": "均线",
    "conservative": "保守",
}
# 内置方案固定展示顺序；未知内置追加在末尾。
BUILTIN_ORDER = ("balanced", "technical", "ma_system", "conservative")

DISPLAY_NAME_MAX = 10

_lock = threading.Lock()
# key -> (expires_at_monotonic, result)
_cache: dict[str, tuple[float, dict[str, Any]]] = {}
# key -> 最近一次成功结果：上游瞬时失败时回显旧值（stale=true）。
_last_good: dict[str, dict[str, Any]] = {}


def _dashed(trade_date: str) -> str:
    """``20261106`` / ``2026-11-06`` → ``2026-11-06``；无法识别时原样返回。"""
    text = (trade_date or "").strip()
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text


def _truncate(name: str) -> str:
    """超过 10 个字截断为「前 10 字 + …」。"""
    return name if len(name) <= DISPLAY_NAME_MAX else name[:DISPLAY_NAME_MAX] + "…"


def _position_pct(avg: Any) -> int | None:
    """0~1 均值 → 整数百分比；无效值返回 None。"""
    if avg is None:
        return None
    try:
        value = float(avg)
    except (TypeError, ValueError):
        return None
    if value != value:  # NaN
        return None
    return round(value * 100)


def _scheme_item(raw: dict[str, Any], *, builtin: bool) -> dict[str, Any]:
    """上游单个方案 → 看板字段。"""
    name = str(raw.get("name") or raw.get("scheme_id") or "")
    scheme_id = str(raw.get("scheme_id") or "")
    item: dict[str, Any] = {
        "scheme_id": scheme_id,
        "name": name,
        "display_name": _truncate(name),
        "risk_profile": raw.get("risk_profile"),
        "position_pct": _position_pct(raw.get("avg_position")),
        "positions": raw.get("positions") or {},
    }
    if builtin:
        item["short_name"] = BUILTIN_SHORT_NAMES.get(scheme_id) or _truncate(name)
    if raw.get("updated_at"):
        item["updated_at"] = raw["updated_at"]
    return item


def _order_builtin(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """内置方案按固定顺序排列，未知的追加在末尾（保持上游顺序）。"""
    by_id = {item["scheme_id"]: item for item in items}
    ordered = [by_id[scheme_id] for scheme_id in BUILTIN_ORDER if scheme_id in by_id]
    ordered.extend(item for item in items if item["scheme_id"] not in BUILTIN_ORDER)
    return ordered


def _map_payload(payload: dict[str, Any], requested: str) -> dict[str, Any]:
    """上游 payload → 看板结构（含 4+1+下拉 的拆分）。"""
    builtin = _order_builtin(
        [_scheme_item(item, builtin=True) for item in payload.get("builtin") or []]
    )
    user_items = [
        _scheme_item(item, builtin=False) for item in payload.get("user_schemes") or []
    ]
    total = int(payload.get("user_schemes_total") or len(user_items))
    return {
        "requested_trade_date": requested,
        "trade_date": payload.get("trade_date"),
        "builtin": builtin,
        # 第 5 个 = updated_at 最新的用户方案；其余进下拉（总上限 10 = 1 + 9）。
        "user_scheme": user_items[0] if user_items else None,
        "user_schemes_more": user_items[1:USER_SCHEMES_LIMIT],
        "user_schemes_total": total,
        "missing": payload.get("missing") or [],
        "source": BASE_URL,
    }


def _fetch(requested: str) -> dict[str, Any]:
    url = f"{BASE_URL}/market/scheme-positions"
    resp = httpx.get(
        url,
        params={"trade_date": requested, "user_schemes_limit": USER_SCHEMES_LIMIT},
        timeout=TIMEOUT_S,
    )
    resp.raise_for_status()
    payload = resp.json()
    if not isinstance(payload, dict):
        raise ValueError("上游响应不是 JSON 对象")
    return payload


def get_position_advice(trade_date: str) -> dict[str, Any]:
    """返回「4 内置 + 1 用户方案 + 下拉」的仓位快照（带 60s 缓存 / stale 回显）。"""
    requested = _dashed(trade_date)
    now = time.monotonic()
    with _lock:
        cached = _cache.get(requested)
        if cached and now < cached[0]:
            return dict(cached[1])

    result: dict[str, Any] = {
        "requested_trade_date": requested,
        "trade_date": None,
        "builtin": [],
        "user_scheme": None,
        "user_schemes_more": [],
        "user_schemes_total": 0,
        "missing": [],
        "source": BASE_URL,
    }
    try:
        payload = _fetch(requested)
        result.update(_map_payload(payload, requested))
    except Exception as exc:  # noqa: BLE001 - 外部依赖失败不影响看板
        logger.warning("position-advice: 拉取失败 %s (%s)", requested, exc)
        result["error"] = f"{type(exc).__name__}: {exc}"

    with _lock:
        if result.get("trade_date") is not None:
            _last_good[requested] = dict(result)
        elif _last_good.get(requested):
            # 上游瞬时失败：回显最近一次成功值（stale），避免整块仓位消失。
            result = {**_last_good[requested], "error": result.get("error", ""), "stale": True}
        ttl = (
            CACHE_TTL_S
            if result.get("trade_date") is not None and not result.get("stale")
            else ERROR_CACHE_TTL_S
        )
        _cache[requested] = (now + ttl, dict(result))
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
