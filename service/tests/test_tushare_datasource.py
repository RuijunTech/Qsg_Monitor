"""Tushare 数据源适配器测试（离线，不访问网络）。"""

import pytest

from app.datasources import tushare


@pytest.fixture
def temp_db(monkeypatch, tmp_path):
    db_path = tmp_path / "tushare.db"
    monkeypatch.setenv("TUSHARE_DATABASE_URL", f"sqlite:///{db_path}")
    return db_path


def test_list_apis(temp_db):
    apis = tushare.list_apis()
    assert "limit_list_d" in apis
    assert "dc_index" in apis
    assert len(apis) >= 20  # 22 个接口


def test_query_empty_db_returns_empty(temp_db):
    result = tushare.query("limit_list_d", {})
    assert result == []


def test_query_unknown_api_raises(temp_db):
    with pytest.raises(ValueError):
        tushare.query("nope", {})


def test_query_unsupported_param_raises(temp_db):
    with pytest.raises(ValueError):
        tushare.query("limit_list_d", {"bogus_param": 1})
