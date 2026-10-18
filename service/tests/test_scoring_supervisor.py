"""P3-01：supervisor 控制面骨架（令牌、状态、进程登记、ppid 看护）。"""

import threading

import pytest
from fastapi.testclient import TestClient

from app.supervisor import control_server as cs

TOKEN = "test-token-abc"


@pytest.fixture()
def client():
    app = cs.create_app(TOKEN, expected_ppid=1234, ppid_provider=lambda: 1234)
    return TestClient(app)


def _auth(token: str = TOKEN) -> dict:
    return {"Authorization": f"Bearer {token}"}


def test_requires_token(client):
    assert client.get("/status").status_code == 401
    assert client.get("/status", headers=_auth("wrong")).status_code == 401
    assert client.post("/start", json={"name": "f", "pid": 1}).status_code == 401


def test_status_shape(client):
    body = client.get("/status", headers=_auth()).json()
    assert body["state"] == "RUNNING"
    assert body["parent_pid"] == 1234
    assert body["parent_alive"] is True
    assert body["processes"] == []
    assert isinstance(body["uptime_s"], float)


def test_start_is_idempotent_for_same_pid(client):
    payload = {"name": "factor_main", "pid": 4242, "role": "factor", "release_id": "r1"}
    first = client.post("/start", json=payload, headers=_auth())
    assert first.status_code == 201
    assert first.json()["status"] == cs.PROCESS_RUNNING
    second = client.post("/start", json=payload, headers=_auth())
    assert second.status_code == 201
    assert second.json()["started_at"] == first.json()["started_at"]


def test_start_conflicting_pid_rejected(client):
    client.post("/start", json={"name": "f", "pid": 1}, headers=_auth())
    resp = client.post("/start", json={"name": "f", "pid": 2}, headers=_auth())
    assert resp.status_code == 409


def test_stop_unknown_process_404(client):
    assert client.post("/stop", json={"name": "ghost"}, headers=_auth()).status_code == 404


def test_stop_and_heartbeat(client):
    client.post("/start", json={"name": "runner", "pid": 7, "role": "runner"}, headers=_auth())
    hb = client.post("/heartbeat", json={"name": "runner"}, headers=_auth())
    assert hb.status_code == 200
    assert hb.json()["last_heartbeat_at"]
    stopped = client.post("/stop", json={"name": "runner", "reason": "candidate failed"}, headers=_auth())
    assert stopped.json()["status"] == cs.PROCESS_STOPPED
    assert client.get("/status", headers=_auth()).json()["processes"][0]["status"] == cs.PROCESS_STOPPED
    # 停止后可以同名重启（不同 pid）
    restarted = client.post("/start", json={"name": "runner", "pid": 8, "role": "runner"}, headers=_auth())
    assert restarted.status_code == 201


def test_heartbeat_unknown_process_404(client):
    assert client.post("/heartbeat", json={"name": "ghost"}, headers=_auth()).status_code == 404


def test_shutdown_sets_flag(client):
    app_state = client.app.state.supervisor
    resp = client.post("/shutdown", headers=_auth())
    assert resp.status_code == 200
    assert resp.json()["state"] == "STOPPING"
    assert app_state.shutdown_requested is True
    assert client.get("/status", headers=_auth()).json()["state"] == "STOPPING"


def test_parent_alive_semantics():
    assert cs.parent_alive(1234, lambda: 1234) is True
    assert cs.parent_alive(1234, lambda: 1) is False   # 被 init 收养
    assert cs.parent_alive(1234, lambda: 999) is False
    assert cs.parent_alive(1, lambda: 1) is False


def test_watchdog_triggers_once_when_orphaned():
    state = cs.SupervisorState(token=TOKEN, expected_ppid=42, ppid_provider=lambda: 42)
    fired = threading.Event()
    calls = []

    def _orphan():
        calls.append(1)
        fired.set()

    thread = cs.start_ppid_watchdog(
        state,
        interval=0.01,
        on_orphan=_orphan,
    )
    # 模拟父进程消失
    state.ppid_provider = lambda: 1
    assert fired.wait(2.0), "看护线程未触发"
    thread.join(timeout=2.0)
    assert state.shutdown_requested is True
    assert len(calls) == 1


def test_create_app_requires_token():
    with pytest.raises(cs.SupervisorError):
        cs.create_app("")


def test_discard_candidate_falls_back_to_main_role(monkeypatch):
    """promote 成功但 activate 失败的半成品 main 链也要被回收。"""
    from app.scoring import supervisor_ops
    from app.supervisor.client import SupervisorClientError

    calls = []

    class FakeClient:
        def __init__(self, url):
            self.url = url

        def stop_chain(self, task_id, role, *, purge=False):
            calls.append((task_id, role, purge))
            if role == "candidate":
                raise SupervisorClientError("not running", status=404)
            return {"purged": ["qsg_factors_candidate_t"]}

    monkeypatch.setenv("QSG_SUPERVISOR_URL", "http://localhost:1")
    monkeypatch.setattr("app.supervisor.client.SupervisorClient", FakeClient)

    purged = supervisor_ops.discard_candidate("t")

    assert calls == [("t", "candidate", True), ("t", "main", True)]
    assert purged == ["qsg_factors_candidate_t"]


def test_discard_candidate_ignores_missing_chain_and_supervisor(monkeypatch):
    from app.scoring import supervisor_ops
    from app.supervisor.client import SupervisorClientError

    monkeypatch.delenv("QSG_SUPERVISOR_URL", raising=False)
    assert supervisor_ops.discard_candidate("t") == []

    monkeypatch.setenv("QSG_SUPERVISOR_URL", "http://localhost:1")

    class FakeClient:
        def __init__(self, url):
            pass

        def stop_chain(self, task_id, role, *, purge=False):
            raise SupervisorClientError("not running", status=404)

    monkeypatch.setattr("app.supervisor.client.SupervisorClient", FakeClient)
    assert supervisor_ops.discard_candidate("t") == []
