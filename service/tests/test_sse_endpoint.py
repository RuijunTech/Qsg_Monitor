"""SSE 端点测试：过滤逻辑纯函数 + 鉴权冒烟。

SSE 流式本身依赖 mock 源持续灌数据，in-process 测试会因"无数据→无首个 body 块"而阻塞，
故把过滤逻辑抽为 filter_to_event 直接单测，HTTP 层只做鉴权/路由冒烟。
"""

import pytest

from app import state
from app.ingress.records import SignalRecord, StrategyRecord
from app.sse.endpoint import filter_to_event
from app.subscriptions.models import Subscription, SubscriptionFilter


def _reset_store() -> None:
    state.store._subs.clear()


def _add_sub(**kwargs) -> None:
    state.store.add(
        Subscription(
            tenant_id="tenant_demo",
            user_id="user_demo",
            name="s",
            filter=SubscriptionFilter(**kwargs),
        )
    )


def test_filter_to_event_matching_signal():
    _reset_store()
    _add_sub(signal_ids=["pct_change"])
    rec = SignalRecord(signal_id="pct_change", symbol="600000.SH", timestamp=1, score=0.1)
    ev = filter_to_event(rec, "user_demo")
    assert ev is not None
    assert ev["event"] == "signal"
    assert "pct_change" in ev["data"]


def test_filter_to_event_non_matching():
    _reset_store()
    _add_sub(signal_ids=["pct_change"])
    rec = SignalRecord(signal_id="turnover_norm", symbol="600000.SH", timestamp=1, score=0.1)
    assert filter_to_event(rec, "user_demo") is None


def test_filter_to_event_strategy_kind():
    _reset_store()
    _add_sub(strategy_ids=["first_board"])
    rec = StrategyRecord(strategy_id="first_board", symbol="600000.SH", timestamp=1, score=0.1)
    ev = filter_to_event(rec, "user_demo")
    assert ev is not None
    assert ev["event"] == "strategy"


@pytest.mark.asyncio
async def test_sse_endpoint_requires_auth():
    from httpx import ASGITransport, AsyncClient

    from app.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/sse/stream")
        assert resp.status_code == 401
