"""Supervisor 控制面客户端：HTTP 超时必须覆盖服务端阻塞等待。"""

import pytest

from app.supervisor.client import SupervisorClient, SupervisorClientError


def _client(**kwargs) -> SupervisorClient:
    return SupervisorClient("http://127.0.0.1:9", "t", **kwargs)


def test_start_chain_http_timeout_covers_server_wait(monkeypatch):
    client = _client()
    seen = {}

    def fake_request(method, path, payload=None, *, timeout=None):
        seen.update(method=method, path=path, payload=payload, timeout=timeout)
        return {"ok": True}

    monkeypatch.setattr(client, "_request", fake_request)
    assert client.start_chain({"task_id": "t1"}, timeout=60) == {"ok": True}
    assert seen["method"] == "POST"
    assert seen["path"] == "/chains/start"
    assert seen["payload"]["timeout"] == 60
    # 服务端最多等 60s 才返回 409/201，客户端不能在第 30s 先断
    assert seen["timeout"] > 60


def test_request_uses_default_timeout(monkeypatch):
    client = _client(timeout=5)
    calls = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b"{}"

    def fake_urlopen(request, timeout=None):
        calls["timeout"] = timeout
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    assert client.health() == {}
    assert calls["timeout"] == 5


def test_request_timeout_is_actionable(monkeypatch):
    client = _client(timeout=1)

    def fake_urlopen(request, timeout=None):
        raise TimeoutError("timed out")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    with pytest.raises(SupervisorClientError) as err:
        client.health()
    assert "超时" in str(err.value)
    assert err.value.status is None  # 交给 handler 判为 transient


def test_promote_hits_promote_endpoint(monkeypatch):
    client = _client()
    seen = {}

    def fake_request(method, path, payload=None, *, timeout=None):
        seen.update(method=method, path=path, payload=payload, timeout=timeout)
        return {"role": "main"}

    monkeypatch.setattr(client, "_request", fake_request)
    assert client.promote("t1", release_id="r1") == {"role": "main"}
    assert seen["method"] == "POST"
    assert seen["path"] == "/chains/promote"
    assert seen["payload"] == {"task_id": "t1", "release_id": "r1"}
    # 转正要停/Restart Runner，给足服务端时间
    assert seen["timeout"] >= 60


def test_stop_chain_purge_flag(monkeypatch):
    client = _client()
    seen = {}

    def fake_request(method, path, payload=None, *, timeout=None):
        seen.update(payload=payload)
        return {"purged": ["seg"]}

    monkeypatch.setattr(client, "_request", fake_request)
    assert client.stop_chain("t1", "candidate", purge=True) == {"purged": ["seg"]}
    assert seen["payload"] == {"task_id": "t1", "role": "candidate", "purge": True}

    client.stop_chain("t1", "candidate")
    assert seen["payload"] == {"task_id": "t1", "role": "candidate"}
