"""M7 路由测试（stub Claude client，不访问真实 API）。"""

import pytest
from fastapi.testclient import TestClient

from app import state
from app.ai_generation.catalog import MetadataCatalog
from app.ai_generation.prompts import PromptBuilder
from app.ai_generation.service import ArtifactGenerationService, InMemoryActivation
from app.ai_generation.store import InMemoryArtifactStore
from app.ai_generation.validation import ExpressionValidator
from app.main import app


class StubClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    async def generate_json(self, *, system, messages):
        self.calls.append((system, messages))
        return self.response


SIGNAL_RESPONSE = {
    "name": "涨幅信号",
    "description": "涨幅",
    "expression": "c / p - 1",
    "var_map": {"c": "close", "p": "prev_close"},
    "required_fields": [{"name": "close"}, {"name": "prev_close"}],
}

STRATEGY_RESPONSE = {
    "name": "首板策略",
    "description": "加权",
    "expression": "0.6 * a + 0.4 * b",
    "var_map": {"a": "pct_change", "b": "turnover_norm"},
}


@pytest.fixture
def stub(monkeypatch):
    store = InMemoryArtifactStore()
    catalog = MetadataCatalog()
    validator = ExpressionValidator(catalog)
    prompts = PromptBuilder(catalog)
    activation = InMemoryActivation()
    stub_client = StubClient(SIGNAL_RESPONSE)
    service = ArtifactGenerationService(
        client=stub_client, store=store, catalog=catalog,
        validator=validator, prompts=prompts, activation=activation,
    )
    monkeypatch.setattr(state, "artifact_store", store)
    monkeypatch.setattr(state, "generation_service", service)
    return stub_client


def _token(client: TestClient) -> str:
    return client.post("/auth/login", json={"username": "demo", "password": "demo"}).json()["access_token"]


def _headers(client: TestClient) -> dict:
    return {"Authorization": f"Bearer {_token(client)}"}


def test_requires_auth():
    client = TestClient(app)
    assert client.post("/ai-generation/artifacts/generate", json={"kind": "signal", "description": "x"}).status_code == 401


def test_generate_signal(stub):
    client = TestClient(app)
    resp = client.post(
        "/ai-generation/artifacts/generate",
        json={"kind": "signal", "description": "涨幅超过阈值"},
        headers=_headers(client),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["kind"] == "signal"
    assert body["active_version_id"] is not None
    # 信号路径触发了 activation
    assert len(state.generation_service.activation.signals) == 1


def test_generate_strategy(stub):
    stub.response = STRATEGY_RESPONSE
    client = TestClient(app)
    resp = client.post(
        "/ai-generation/artifacts/generate",
        json={"kind": "strategy", "description": "首板加权"},
        headers=_headers(client),
    )
    assert resp.status_code == 200
    assert resp.json()["kind"] == "strategy"
    assert len(state.generation_service.activation.strategies) == 1


def test_generate_invalid_expression_rejected(stub):
    stub.response = {
        "name": "恶意", "description": "",
        "expression": "__import__('os')", "var_map": {}, "required_fields": [],
    }
    client = TestClient(app)
    resp = client.post(
        "/ai-generation/artifacts/generate",
        json={"kind": "signal", "description": "恶意"},
        headers=_headers(client),
    )
    assert resp.status_code == 422


def test_edit_expression_and_rollback(stub):
    client = TestClient(app)
    headers = _headers(client)
    gen = client.post(
        "/ai-generation/artifacts/generate",
        json={"kind": "signal", "description": "涨幅"},
        headers=headers,
    ).json()
    artifact_id = gen["id"]

    # 编辑表达式 → 新 revision
    edit = client.patch(
        f"/ai-generation/artifacts/{artifact_id}/expression",
        json={"expression": "c / p - 1 >= 0.08", "var_map": {"c": "close", "p": "prev_close"}, "required_fields": [{"name": "close"}, {"name": "prev_close"}]},
        headers=headers,
    )
    assert edit.status_code == 200
    assert edit.json()["revision"] == 2
    assert edit.json()["source"] == "manual_expression_edit"

    # 回滚到 rev 1
    versions = client.get(f"/ai-generation/artifacts/{artifact_id}/versions", headers=headers).json()
    v1_id = versions[0]["id"]
    roll = client.post(
        f"/ai-generation/artifacts/{artifact_id}/versions/{v1_id}/rollback",
        headers=headers,
    )
    assert roll.status_code == 200
    assert roll.json()["revision"] == 3
    assert roll.json()["source"] == "rollback"
