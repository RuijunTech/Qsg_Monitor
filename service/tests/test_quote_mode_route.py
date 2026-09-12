"""/quote/mode 路由测试。"""

import asyncio

from fastapi.testclient import TestClient

from app import state
from app.main import app
from app.quote import control as ctrl_mod
from app.quote.control import QuoteControl


def test_get_mode_without_control_returns_unknown():
    """未进入 lifespan 时 quote_control 为 None，GET 返回 unknown 而非报错。"""
    state.quote_control = None
    client = TestClient(app)
    resp = client.get("/quote/mode")
    assert resp.status_code == 200
    body = resp.json()
    assert body["mode"] == "unknown"
    assert body["running"] is False
    assert "available_dates" in body
    assert "latest_tick_time" in body
    assert body["paused"] is False
    assert body["seeking"] is False


def test_post_mode_without_control_503():
    state.quote_control = None
    client = TestClient(app)
    resp = client.post("/quote/mode", json={"mode": "live"})
    assert resp.status_code == 503


def test_post_mode_switch_replay(tmp_path, monkeypatch):
    """注入 control + 回放数据，POST 切到 replay 应成功并反映状态。"""
    day = tmp_path / "20260911"
    day.mkdir()
    (day / "limit_tick.csv").write_text(
        "code,time,price,pre_close,open,high,low,upper_limit,lower_limit,recv_idx\n"
        "000001,09:30:00.000,10.0,9.9,9.9,10.1,9.8,10.9,8.9,0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(ctrl_mod, "REPLAY_ROOT", tmp_path)
    import app.market.context as ctx
    monkeypatch.setattr(ctx, "load_for_trade_date", lambda d: None)
    state.quote_control = QuoteControl(consume=lambda t: None)
    try:
        client = TestClient(app)
        resp = client.post("/quote/mode", json={"mode": "replay", "date": "20260911", "speed": 2.0})
        assert resp.status_code == 200
        body = resp.json()
        assert body["mode"] == "replay"
        assert body["date"] == "20260911"
        assert body["speed"] == 2.0
        assert "20260911" in body["available_dates"]
    finally:
        asyncio.run(state.quote_control.shutdown())
        state.quote_control = None


def test_post_mode_replay_bad_date_400():
    state.quote_control = QuoteControl(consume=lambda t: None)
    try:
        client = TestClient(app)
        resp = client.post("/quote/mode", json={"mode": "replay", "date": "2026"})
        assert resp.status_code == 400
    finally:
        state.quote_control = None
