"""/market/data-health 不得因 QuoteControl 单例取法错误而 500。"""

from __future__ import annotations

from app import state as app_state
from app.market import router as market_router


def test_data_health_returns_replay_status(monkeypatch):
    monkeypatch.setattr(market_router.mkt, "prev_limit_up", {"000001.SZ": object()})
    monkeypatch.setattr(market_router.mkt.tick_cache, "get_all", lambda: {"000001.SZ": object()})
    monkeypatch.setattr(app_state, "quote_control", None)
    monkeypatch.setattr(app_state, "signal_ingest", None)

    result = market_router.get_data_health()

    checks = {c["check"]: c for c in result["checks"]}
    assert checks["prev_limit_data"]["passed"] is True
    assert checks["snapshot_data"]["passed"] is True
    assert checks["replay_status"]["passed"] is True
    assert "mode" in checks["replay_status"]
