"""鉴权与订阅 CRUD 测试。"""

from fastapi.testclient import TestClient

from app.main import app


def _login(client: TestClient) -> str:
    resp = client.post("/auth/login", json={"username": "demo", "password": "demo"})
    assert resp.status_code == 200
    return resp.json()["access_token"]


def test_login_success():
    client = TestClient(app)
    token = _login(client)
    assert token  # 非空 JWT


def test_login_failure():
    client = TestClient(app)
    resp = client.post("/auth/login", json={"username": "demo", "password": "wrong"})
    assert resp.status_code == 401


def test_protected_endpoint_requires_token():
    client = TestClient(app)
    assert client.get("/subscriptions").status_code == 401


def test_subscriptions_crud():
    client = TestClient(app)
    token = _login(client)
    headers = {"Authorization": f"Bearer {token}"}

    resp = client.post(
        "/subscriptions",
        json={"name": "s1", "filter": {"signal_ids": ["pct_change"]}},
        headers=headers,
    )
    assert resp.status_code == 200
    sub_id = resp.json()["id"]

    listing = client.get("/subscriptions", headers=headers)
    assert listing.status_code == 200
    assert len(listing.json()) == 1

    d = client.delete(f"/subscriptions/{sub_id}", headers=headers)
    assert d.status_code == 200
    assert client.get("/subscriptions", headers=headers).json() == []
