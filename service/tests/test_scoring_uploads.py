"""P2-02：上传暂存（大小/扩展名/zip 结构/SHA-256）与 `/admin/scoring/uploads`。"""

import hashlib
import io
import zipfile

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.schemas import TokenPayload
from app.scoring import router_admin, uploads
from app.scoring.auth import require_admin


def _pyz_bytes(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _valid_pyz() -> bytes:
    return _pyz_bytes({"__main__.py": b"print('hi')\n", "limit_up/__init__.py": b""})


def test_create_session_and_save_factor(control_conn):
    session_id = uploads.create_session(control_conn, "user_demo")
    payload = b"\x7fELFfake"
    result = uploads.save_upload(
        control_conn,
        session_id=session_id,
        kind=uploads.KIND_FACTOR,
        filename="libfoo_signal.so",
        stream=io.BytesIO(payload),
    )
    assert result.sha256 == hashlib.sha256(payload).hexdigest()
    assert result.path.read_bytes() == payload
    row = uploads.get_session(control_conn, session_id)
    assert row["factor_sha256"] == result.sha256
    assert row["factor_file_path"] == str(result.path)
    assert result.path.parent.name == "factor"


def test_save_score_file_and_manifest(control_conn):
    session_id = uploads.create_session(control_conn, "user_demo")
    data = _valid_pyz()
    result = uploads.save_upload(
        control_conn,
        session_id=session_id,
        kind=uploads.KIND_SCORE,
        filename="limit_up.pyz",
        stream=io.BytesIO(data),
    )
    assert result.size == len(data)
    assert uploads.get_session(control_conn, session_id)["score_sha256"] == result.sha256
    manifest = (uploads.session_dir(session_id) / "upload-manifest.json").read_text()
    assert "limit_up.pyz" in manifest
    assert result.sha256 in manifest


def test_size_limit_enforced_and_partial_removed(control_conn):
    session_id = uploads.create_session(control_conn, "user_demo")
    with pytest.raises(uploads.UploadTooLarge):
        uploads.save_upload(
            control_conn,
            session_id=session_id,
            kind=uploads.KIND_FACTOR,
            filename="a.so",
            stream=io.BytesIO(b"x" * 2048),
            max_bytes=1024,
        )
    target_dir = uploads.session_dir(session_id) / "factor"
    assert list(target_dir.glob("*")) == []


@pytest.mark.parametrize(
    "kind,filename",
    [
        (uploads.KIND_FACTOR, "a.pyz"),
        (uploads.KIND_SCORE, "a.so"),
        (uploads.KIND_FACTOR, "dir/a.so"),
        (uploads.KIND_SCORE, "..pyz"),
        ("other", "a.so"),
    ],
)
def test_bad_names_rejected(control_conn, kind, filename):
    session_id = uploads.create_session(control_conn, "user_demo")
    with pytest.raises(uploads.UploadError):
        uploads.save_upload(
            control_conn,
            session_id=session_id,
            kind=kind,
            filename=filename,
            stream=io.BytesIO(b"data"),
        )


def test_bad_zip_rejected(control_conn):
    session_id = uploads.create_session(control_conn, "user_demo")
    with pytest.raises(uploads.UploadInvalid):
        uploads.save_upload(
            control_conn,
            session_id=session_id,
            kind=uploads.KIND_SCORE,
            filename="bad.pyz",
            stream=io.BytesIO(b"not a zip"),
        )


def test_pyz_missing_main_rejected(control_conn):
    session_id = uploads.create_session(control_conn, "user_demo")
    with pytest.raises(uploads.UploadInvalid):
        uploads.save_upload(
            control_conn,
            session_id=session_id,
            kind=uploads.KIND_SCORE,
            filename="nomain.pyz",
            stream=io.BytesIO(_pyz_bytes({"limit_up.py": b""})),
        )


def test_pyz_path_traversal_rejected(control_conn):
    session_id = uploads.create_session(control_conn, "user_demo")
    with pytest.raises(uploads.UploadInvalid):
        uploads.save_upload(
            control_conn,
            session_id=session_id,
            kind=uploads.KIND_SCORE,
            filename="evil.pyz",
            stream=io.BytesIO(_pyz_bytes({"__main__.py": b"", "../evil.py": b""})),
        )


# ── 接口层 ──────────────────────────────────────────────────────────────────


@pytest.fixture()
def client(control_conn):
    app = FastAPI()
    app.include_router(router_admin.router)
    app.dependency_overrides[router_admin.get_conn] = lambda: control_conn
    app.dependency_overrides[require_admin] = lambda: TokenPayload(
        user_id="admin_demo", tenant_id="tenant_demo", roles=["admin"]
    )
    return TestClient(app)


def test_upload_endpoint_happy_path(client, control_conn):
    resp = client.post(
        "/admin/scoring/uploads",
        files={"score": ("limit_up.pyz", _valid_pyz(), "application/zip")},
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "STAGING"
    assert body["files"][0]["kind"] == "score"
    assert body["files"][0]["filename"] == "limit_up.pyz"
    assert len(body["files"][0]["sha256"]) == 64
    row = uploads.get_session(control_conn, body["upload_session_id"])
    assert row["score_sha256"] == body["files"][0]["sha256"]


def test_upload_endpoint_requires_some_file(client):
    assert client.post("/admin/scoring/uploads").status_code == 400


def test_upload_endpoint_rejects_too_large(client, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_MAX_UPLOAD_BYTES", "8")
    resp = client.post(
        "/admin/scoring/uploads",
        files={"factor": ("a.so", b"x" * 64, "application/octet-stream")},
    )
    assert resp.status_code == 413


def test_upload_endpoint_rejects_bad_extension(client):
    resp = client.post(
        "/admin/scoring/uploads",
        files={"factor": ("a.txt", b"x", "text/plain")},
    )
    assert resp.status_code == 400


def test_upload_to_missing_session_404(client):
    resp = client.post(
        "/admin/scoring/uploads",
        data={"upload_session_id": "no-such-session"},
        files={"factor": ("a.so", b"x", "application/octet-stream")},
    )
    assert resp.status_code == 404
