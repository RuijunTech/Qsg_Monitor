"""看板头部仓位徽标：market-timing ``/market/position-advice`` 聚合口径。"""

from __future__ import annotations

import pytest

from app.board import position_advice


class _Resp:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self):
        return self._payload


@pytest.fixture(autouse=True)
def _clear_cache():
    position_advice.clear_cache()
    yield
    position_advice.clear_cache()


def _payload(values, trade_date="2026-11-06"):
    return {
        "trade_date": trade_date,
        "requested_trade_date": trade_date,
        "items": [
            {"trade_date": trade_date, "symbol": f"00000{i}.SH", "base_position": v}
            for i, v in enumerate(values)
        ],
    }


def test_average_base_position_to_two_decimal_percent(monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append((url, params))
        return _Resp(_payload([0.0817, 0.0838, 0.0822, 0.0702]))

    monkeypatch.setattr(position_advice.httpx, "get", fake_get)
    out = position_advice.get_position_advice("20261106", limit=20)

    assert out["position_pct"] == 8.0
    assert out["avg_base_position"] == 0.08
    assert out["count"] == 4
    assert out["trade_date"] == "2026-11-06"
    assert "error" not in out
    # 8 位日期转成上游要求的 YYYY-MM-DD
    assert calls[0][1]["trade_date"] == "2026-11-06"
    assert calls[0][1]["limit"] == 20


def test_bad_items_are_skipped(monkeypatch):
    payload = _payload([0.10, None, "0.20", 0.30])
    monkeypatch.setattr(position_advice.httpx, "get", lambda *a, **k: _Resp(payload))
    out = position_advice.get_position_advice("2026-11-06")
    assert out["count"] == 3  # None 跳过；0.10 / "0.20" / 0.30
    assert out["position_pct"] == 20.0


def test_upstream_failure_returns_null_without_raising(monkeypatch):
    def boom(*args, **kwargs):
        raise position_advice.httpx.ConnectError("boom")

    monkeypatch.setattr(position_advice.httpx, "get", boom)
    out = position_advice.get_position_advice("20261106")
    assert out["position_pct"] is None
    assert out["count"] == 0
    assert out["error"]


def test_empty_items_returns_null(monkeypatch):
    monkeypatch.setattr(
        position_advice.httpx, "get", lambda *a, **k: _Resp({"trade_date": "2026-11-06", "items": []})
    )
    out = position_advice.get_position_advice("20261106")
    assert out["position_pct"] is None
    assert "error" in out


def test_result_is_cached(monkeypatch):
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append(1)
        return _Resp(_payload([0.08]))

    monkeypatch.setattr(position_advice.httpx, "get", fake_get)
    first = position_advice.get_position_advice("20261106")
    second = position_advice.get_position_advice("20261106")
    assert first == second
    assert len(calls) == 1


def test_mean_rounds_half_up_to_two_decimals(monkeypatch):
    """平均值按四舍五入（HALF_UP）保留两位：0.085 → 0.09（不是银行家舍入的 0.08）。"""
    monkeypatch.setattr(
        position_advice.httpx, "get", lambda *a, **k: _Resp(_payload([0.085]))
    )
    out = position_advice.get_position_advice("20261106")
    assert out["avg_base_position"] == 0.09
    assert out["position_pct"] == 9.0


def test_failure_falls_back_to_last_good_value(monkeypatch):
    """上游瞬时超时：回显最近一次成功值（stale=true），不让徽标消失。"""
    monkeypatch.setattr(position_advice.httpx, "get", lambda *a, **k: _Resp(_payload([0.0792])))
    ok = position_advice.get_position_advice("20261106")
    assert ok["position_pct"] == 8.0 and "stale" not in ok

    # 让成功缓存过期，再让上游失败
    with position_advice._lock:
        for key in list(position_advice._cache):
            position_advice._cache[key] = (0.0, position_advice._cache[key][1])

    def boom(*args, **kwargs):
        raise position_advice.httpx.ReadTimeout("slow")

    monkeypatch.setattr(position_advice.httpx, "get", boom)
    out = position_advice.get_position_advice("20261106")
    assert out["position_pct"] == 8.0
    assert out["stale"] is True
    assert out["error"]
