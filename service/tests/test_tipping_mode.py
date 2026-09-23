"""翘板模式04：今日曾跌停 ∧ 已撬开（实时视图，数据源=Python tick 流）。"""

import sqlite3
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.deps import get_current_user
from app.board import columns, sources, tipping_mode
from app.board.router import router as board_routes
from app.persistence.schema import init_immutable_db


@pytest.fixture(autouse=True)
def _reset_active():
    """模块级 `_active` 跨用例残留会串味，每个用例前清干净。"""
    tipping_mode._active.clear()
    tipping_mode._active_date = ""
    yield


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _tick(code: str, price: float, low: float, lower_limit: float, pre_close: float = 10.0, amount: float = 1.2e8, time: str = "10:00:00.000") -> SimpleNamespace:
    return SimpleNamespace(
        code=code, time=time, price=price, pre_close=pre_close, low=low,
        lower_limit=lower_limit, acc_turover=amount, upper_limit=11.0,
    )


def _read(path: str, trade_date: str) -> dict[str, dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = {
        str(r["ts_code"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM tipping_mode_snapshot WHERE trade_date = ?", (trade_date,)
        )
    }
    conn.close()
    return rows


def test_schema_creates_tipping_mode_snapshot(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tipping_mode_snapshot)")}
    conn.close()
    assert {"trade_date", "ts_code", "time", "pct_chg", "amount", "price", "auction_pct", "auction_amount"} <= cols


def test_tick_inserts_when_limit_down_pried_open(monkeypatch, tmp_path):
    """曾跌停(9.0) 且现价(9.2) > 跌停价(9.0) → 入池；#9 金额取 tick.acc_turover（真值）。"""
    path = _db(monkeypatch, tmp_path)
    tipping_mode.update_tick("20260915", _tick("600001", price=9.2, low=9.0, lower_limit=9.0, amount=1.2e8))
    rows = _read(path, "20260915")
    assert set(rows) == {"600001.SH"}
    assert rows["600001.SH"]["price"] == 9.2
    assert rows["600001.SH"]["amount"] == 1.2e8  # 真值，非 0.0
    assert rows["600001.SH"]["time"] == "10:00:00"
    assert rows["600001.SH"]["auction_pct"] is None


def test_tick_ignores_when_not_limit_down(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    tipping_mode.update_tick("20260915", _tick("600001", price=10.0, low=9.5, lower_limit=9.0))
    assert _read(path, "20260915") == {}


def test_tick_ignores_when_still_pinned(monkeypatch, tmp_path):
    """曾跌停但仍压在跌停价（现价 == 跌停价）→ 不算撬开。"""
    path = _db(monkeypatch, tmp_path)
    tipping_mode.update_tick("20260915", _tick("600001", price=9.0, low=9.0, lower_limit=9.0))
    assert _read(path, "20260915") == {}


def test_tick_deletes_when_falls_back(monkeypatch, tmp_path):
    """先撬开入池，随后回落压在跌停价 → 从实时视图移除。"""
    path = _db(monkeypatch, tmp_path)
    tipping_mode.update_tick("20260915", _tick("600001", price=9.2, low=9.0, lower_limit=9.0))
    assert set(_read(path, "20260915")) == {"600001.SH"}
    tipping_mode.update_tick("20260915", _tick("600001", price=9.0, low=9.0, lower_limit=9.0))
    assert _read(path, "20260915") == {}


def test_endpoint_merges_tipping_mode(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    monkeypatch.setattr(sources, "latest_trade_date", lambda: "20260915")
    tipping_mode.update_tick("20260915", _tick("600001", price=9.2, low=9.0, lower_limit=9.0))

    app = FastAPI()
    app.include_router(board_routes)
    app.dependency_overrides[get_current_user] = lambda: object()

    response = TestClient(app).get("/board/first-board-auction?date=20260915")
    assert response.status_code == 200
    payload = response.json()
    tables = {t["id"]: t for group in payload["groups"][:3] for t in group["tables"]}
    assert tables["tipping_mode"]["count"] == 1
    row = tables["tipping_mode"]["rows"][0]
    assert set(columns.FIELDS) <= set(row)
    assert row["amount"] == 1.2e8
