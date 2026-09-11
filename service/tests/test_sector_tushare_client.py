"""Tests for service/app/sector/tushare_client.py.

All tests use mocks — no real network calls are made.
"""
import os
import pytest
from unittest.mock import patch, MagicMock
from app.sector.tushare_client import load_token, TushareClient


def test_load_token_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TUSHARE_TOKEN", "test_token_abc")
    assert load_token() == "test_token_abc"


def test_load_token_from_file(monkeypatch, tmp_path):
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    token_file = tmp_path / ".tushare_token"
    token_file.write_text("TOKEN=file_token_xyz\n")
    with patch("app.sector.tushare_client.TOKEN_FILE", str(token_file)):
        assert load_token() == "file_token_xyz"


def test_fetch_parses_response():
    client = TushareClient("fake_token")
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "code": 0,
        "msg": "",
        "data": {
            "fields": ["ts_code", "name"],
            "items": [["000025.KP", "AI硬件"], ["000207.KP", "金属铜"]],
        },
    }
    with patch.object(client._http, "post", return_value=mock_resp):
        rows = client.fetch("kpl_concept_cons", {"trade_date": "20260910"})
    assert len(rows) == 2
    assert rows[0] == {"ts_code": "000025.KP", "name": "AI硬件"}


def test_fetch_raises_on_error():
    client = TushareClient("fake_token")
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"code": 40203, "msg": "无权限", "data": None}
    with patch.object(client._http, "post", return_value=mock_resp):
        with pytest.raises(RuntimeError, match="40203"):
            client.fetch("news", {})
