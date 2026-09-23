"""连板盘中06：与首板盘中03 对称，唯一差别是池判据「昨日涨停（limit_times >= 1）」。"""

import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.deps import get_current_user
from app.board import columns, consecutive_intraday, sources
from app.board.router import router as board_routes
from app.persistence.schema import init_immutable_db


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _seed_daily_limit(path: str, trade_date: str, limit_times: dict[str, int]) -> None:
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) VALUES (?,?,?,?,?,?)",
        [(trade_date, ts, "U", times, 10.0, ts) for ts, times in limit_times.items()],
    )
    conn.commit()
    conn.close()


def _ns(hour: int, minute: int, second: int = 0) -> int:
    return (hour * 3600 + minute * 60 + second) * 1_000_000_000


def _snap(ns: int, price: float, pre_close: float, amount: float, upper_limit: float) -> dict:
    return {
        "tick_time_ns": ns,
        "price": price,
        "pre_close": pre_close,
        "amount": amount,
        "upper_limit": upper_limit,
    }


def _read(path: str, trade_date: str) -> dict[str, dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = {
        str(r["ts_code"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM consecutive_intraday_snapshot WHERE trade_date = ?", (trade_date,)
        )
    }
    conn.close()
    return rows


def test_schema_creates_consecutive_intraday_snapshot(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(consecutive_intraday_snapshot)")}
    conn.close()
    assert {"trade_date", "ts_code", "time", "pct_chg", "amount", "price", "auction_pct", "auction_amount"} <= cols


def test_writer_requires_prev_limit_up(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {"600001.SH": 1})  # 连板
    at_limit = _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=1.0e8, upper_limit=11.0)
    consecutive_intraday.update_snapshot(
        "20260915",
        {"600001.SH": at_limit, "600002.SH": at_limit},  # 600002 无 daily_limit 行 → limit_times 0，排除
    )
    assert set(_read(path, "20260915")) == {"600001.SH"}


def test_writer_ignores_pre_auction_and_deletes_when_below_limit(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {"600001.SH": 3})
    # <09:30 不动
    consecutive_intraday.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(9, 25), price=11.0, pre_close=10.0, amount=0.0, upper_limit=11.0)},
    )
    assert _read(path, "20260915") == {}
    # >=09:30 在涨停价上 → 入池
    consecutive_intraday.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=1.0e8, upper_limit=11.0)},
    )
    assert set(_read(path, "20260915")) == {"600001.SH"}
    # 炸板 → 移除
    consecutive_intraday.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(10, 5), price=10.5, pre_close=10.0, amount=1.2e8, upper_limit=11.0)},
    )
    assert _read(path, "20260915") == {}


def test_endpoint_merges_consecutive_intraday(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {"600001.SH": 2})
    monkeypatch.setattr(sources, "latest_trade_date", lambda: "20260915")

    consecutive_intraday.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=1.0e8, upper_limit=11.0)},
    )

    app = FastAPI()
    app.include_router(board_routes)
    app.dependency_overrides[get_current_user] = lambda: object()

    response = TestClient(app).get("/board/first-board-auction?date=20260915")
    assert response.status_code == 200
    payload = response.json()
    tables = {t["id"]: t for group in payload["groups"][:3] for t in group["tables"]}
    assert tables["consecutive_intraday"]["count"] == 1

    row = tables["consecutive_intraday"]["rows"][0]
    assert set(columns.FIELDS) <= set(row)
    assert row["time"] == "10:00:00"
    assert row["auction_pct"] is None and row["auction_amount"] is None
