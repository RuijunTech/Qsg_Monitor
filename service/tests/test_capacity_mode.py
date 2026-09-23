"""容量模式02：流通市值≥50亿 ∧ 昨日成交额≥5亿 ∧ 今日涨幅≥7%（实时视图，不要求有板）。"""

import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.deps import get_current_user
from app.board import capacity_mode, columns, sources
from app.board.router import router as board_routes
from app.persistence.schema import init_immutable_db


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _ns(hour: int, minute: int, second: int = 0) -> int:
    return (hour * 3600 + minute * 60 + second) * 1_000_000_000


def _snap(ns: int, price: float, pre_close: float = 10.0, amount: float = 0.0) -> dict:
    return {"tick_time_ns": ns, "price": price, "pre_close": pre_close, "amount": amount,
            "bid_p1": price, "upper_limit": price, "lower_limit": pre_close * 0.9}


def _read(path: str, trade_date: str) -> dict[str, dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = {
        str(r["ts_code"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM capacity_mode_snapshot WHERE trade_date = ?", (trade_date,)
        )
    }
    conn.close()
    return rows


def _mock_hist(monkeypatch, float_mv: dict, prev_amount: dict) -> None:
    monkeypatch.setattr(sources, "load_float_mv", lambda: float_mv)
    monkeypatch.setattr(sources, "load_prev_amount", lambda: prev_amount)


def test_schema_creates_capacity_mode_snapshot(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(capacity_mode_snapshot)")}
    conn.close()
    assert {"trade_date", "ts_code", "time", "pct_chg", "amount", "price", "auction_pct", "auction_amount"} <= cols


def test_writer_requires_all_three_conditions(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _mock_hist(monkeypatch, {"600001.SH": 6e9, "600002.SH": 6e9, "600003.SH": 1e9}, {"600001.SH": 6e8, "600003.SH": 6e8})
    # 10.7/10 = +7.0%
    capacity_mode.update_snapshot(
        "20260915",
        {
            "600001.SH": _snap(_ns(10, 0), price=10.7),  # 三条件全满足
            "600002.SH": _snap(_ns(10, 0), price=10.7),  # 缺昨日成交额
            "600003.SH": _snap(_ns(10, 0), price=10.7),  # 流通市值不足
            "600004.SH": _snap(_ns(10, 0), price=10.2),  # 涨幅不足（+2%）
        },
    )
    assert set(_read(path, "20260915")) == {"600001.SH"}
    assert _read(path, "20260915")["600001.SH"]["pct_chg"] == 7.0


def test_writer_deletes_when_drops_below_pct(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _mock_hist(monkeypatch, {"600001.SH": 6e9}, {"600001.SH": 6e8})
    capacity_mode.update_snapshot("20260915", {"600001.SH": _snap(_ns(10, 0), price=10.7)})
    assert set(_read(path, "20260915")) == {"600001.SH"}
    capacity_mode.update_snapshot("20260915", {"600001.SH": _snap(_ns(10, 5), price=10.2)})
    assert _read(path, "20260915") == {}


def test_writer_ignores_pre_auction_slot(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _mock_hist(monkeypatch, {"600001.SH": 6e9}, {"600001.SH": 6e8})
    capacity_mode.update_snapshot("20260915", {"600001.SH": _snap(0, price=0.0)})
    assert _read(path, "20260915") == {}


def test_endpoint_merges_capacity_mode(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    _mock_hist(monkeypatch, {"600001.SH": 6e9}, {"600001.SH": 6e8})
    monkeypatch.setattr(sources, "latest_trade_date", lambda: "20260915")
    capacity_mode.update_snapshot("20260915", {"600001.SH": _snap(_ns(10, 0), price=10.7)})

    app = FastAPI()
    app.include_router(board_routes)
    app.dependency_overrides[get_current_user] = lambda: object()

    response = TestClient(app).get("/board/first-board-auction?date=20260915")
    assert response.status_code == 200
    payload = response.json()
    tables = {t["id"]: t for group in payload["groups"][:3] for t in group["tables"]}
    assert tables["capacity_mode"]["count"] == 1
    row = tables["capacity_mode"]["rows"][0]
    assert set(columns.FIELDS) <= set(row)
    assert row["pct_chg"] == 7.0
