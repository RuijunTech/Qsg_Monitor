"""看板头部仓位：``/market/scheme-positions`` → 4 内置 + 1 用户方案 + 下拉。"""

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


def _builtin(scheme_id: str, name: str, avg: float, risk: str = "风险中性") -> dict:
    return {
        "scheme_id": scheme_id,
        "name": name,
        "risk_profile": risk,
        "positions": {"000001.SH": avg, "000300.SH": avg, "399006.SZ": avg},
        "avg_position": avg,
    }


def _user(scheme_id: str, name: str, avg: float, updated_at: str) -> dict:
    return {
        "scheme_id": scheme_id,
        "name": name,
        "risk_profile": "收益优先",
        "updated_at": updated_at,
        "positions": {"000001.SH": avg, "000300.SH": avg, "399006.SZ": avg},
        "avg_position": avg,
    }


def _payload(user_count: int = 3, total: int | None = None):
    users = [
        _user(f"u{i:02d}", f"用户方案{i}", 0.05 + i * 0.01, f"2026-11-{20 - i:02d}T09:00:00+00:00")
        for i in range(user_count)
    ]
    return {
        "trade_date": "2026-11-20",
        "requested_trade_date": "2026-11-20",
        # 故意乱序，验证后端按固定顺序重排
        "builtin": [
            _builtin("technical", "technical", 0.08, "收益优先"),
            _builtin("balanced", "balanced", 0.05),
            _builtin("conservative", "conservative", 0.02, "绝对风险厌恶"),
            _builtin("ma_system", "ma_system", 0.06),
        ],
        "user_schemes": users,
        "user_schemes_total": total if total is not None else user_count,
        "missing": [],
    }


def _patch(monkeypatch, payload, calls=None):
    def fake_get(url, params=None, timeout=None):
        if calls is not None:
            calls.append((url, dict(params or {})))
        return _Resp(payload)

    monkeypatch.setattr(position_advice.httpx, "get", fake_get)


def test_maps_builtin_order_short_names_and_percent(monkeypatch):
    calls = []
    _patch(monkeypatch, _payload(), calls)

    data = position_advice.get_position_advice("20261121")

    assert data["trade_date"] == "2026-11-20"
    assert data["requested_trade_date"] == "2026-11-21"
    assert calls[0][1] == {"trade_date": "2026-11-21", "user_schemes_limit": 10}
    assert [item["scheme_id"] for item in data["builtin"]] == [
        "balanced",
        "technical",
        "ma_system",
        "conservative",
    ]
    assert [item["short_name"] for item in data["builtin"]] == ["均衡", "技术", "均线", "保守"]
    assert [item["position_pct"] for item in data["builtin"]] == [5, 8, 6, 2]
    assert data["builtin"][0]["positions"]["000001.SH"] == 0.05


def test_user_scheme_is_latest_and_more_is_capped(monkeypatch):
    _patch(monkeypatch, _payload(user_count=12, total=23))

    data = position_advice.get_position_advice("20261121")

    assert data["user_scheme"]["scheme_id"] == "u00"
    # 总展示上限 10 = 1 常驻 + 9 下拉
    assert len(data["user_schemes_more"]) == 9
    assert [item["scheme_id"] for item in data["user_schemes_more"]] == [
        f"u{i:02d}" for i in range(1, 10)
    ]
    assert data["user_schemes_total"] == 23


def test_display_name_truncates_over_10_chars(monkeypatch):
    payload = _payload(user_count=1)
    payload["user_schemes"][0]["name"] = "这是一个超过十个字的用户方案名称"
    _patch(monkeypatch, payload)

    data = position_advice.get_position_advice("20261121")
    item = data["user_scheme"]
    assert item["name"].startswith("这是一个超过十个字")
    assert item["display_name"] == "这是一个超过十个字的…"
    assert len(item["display_name"]) == 11  # 10 字 + 省略号


def test_empty_user_schemes_hides_fifth(monkeypatch):
    _patch(monkeypatch, _payload(user_count=0, total=0))
    data = position_advice.get_position_advice("20261121")
    assert data["user_scheme"] is None
    assert data["user_schemes_more"] == []
    assert data["user_schemes_total"] == 0
    assert len(data["builtin"]) == 4


def test_cache_avoids_second_request(monkeypatch):
    calls = []
    _patch(monkeypatch, _payload(), calls)
    position_advice.get_position_advice("20261121")
    position_advice.get_position_advice("20261121")
    assert len(calls) == 1


def test_stale_fallback_keeps_last_good(monkeypatch):
    calls = []
    payloads = [_payload(), RuntimeError("upstream down")]

    def fake_get(url, params=None, timeout=None):
        calls.append(params)
        item = payloads.pop(0)
        if isinstance(item, Exception):
            raise item
        return _Resp(item)

    monkeypatch.setattr(position_advice.httpx, "get", fake_get)

    first = position_advice.get_position_advice("20261121")
    assert first.get("stale") is None
    position_advice._cache.clear()  # 只过期缓存，保留 _last_good

    second = position_advice.get_position_advice("20261121")
    assert second["stale"] is True
    assert second["trade_date"] == "2026-11-20"
    assert second["user_scheme"]["scheme_id"] == "u00"
    assert "upstream down" in second["error"]


def test_first_failure_returns_empty(monkeypatch):
    def fake_get(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(position_advice.httpx, "get", fake_get)

    data = position_advice.get_position_advice("20261121")
    assert data["builtin"] == []
    assert data["user_scheme"] is None
    assert data["trade_date"] is None
    assert "boom" in data["error"]
