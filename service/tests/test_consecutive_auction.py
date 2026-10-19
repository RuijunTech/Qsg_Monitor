"""连板竞价05：与首板竞价01 对称，唯一差别是池判据「昨日涨停（limit_times >= 1）」。"""

import sqlite3

from app.board import broadcast, columns, consecutive_auction, first_board_auction, sources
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


def _seed_seal_prob(path: str, trade_date: str, codes: list[str], prob: float = 0.9) -> None:
    """看板展示门槛（>=75%）测试前置：给指定标的写入封板概率。"""
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO strategy_score "
        "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        [(trade_date, code, "limit_up_v1", 50.0, prob, "2026-09-15T10:00:00+08:00") for code in codes],
    )
    conn.commit()
    conn.close()


def _ns(hour: int, minute: int, second: int = 0) -> int:
    return (hour * 3600 + minute * 60 + second) * 1_000_000_000


def _snap(ns: int, price: float, pre_close: float, amount: float, bid_p1: float, upper_limit: float) -> dict:
    return {
        "tick_time_ns": ns,
        "price": price,
        "pre_close": pre_close,
        "amount": amount,
        "bid_p1": bid_p1,
        "upper_limit": upper_limit,
    }


def _read(path: str, trade_date: str) -> dict[str, dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = {
        str(r["ts_code"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM consecutive_auction_snapshot WHERE trade_date = ?", (trade_date,)
        )
    }
    conn.close()
    return rows


def test_schema_creates_consecutive_auction_snapshot(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(consecutive_auction_snapshot)")}
    conn.close()
    assert {"trade_date", "ts_code", "time", "pct_chg", "amount", "price", "auction_pct", "auction_amount"} <= cols


def test_writer_requires_prev_limit_up(monkeypatch, tmp_path):
    """连板竞价：昨日涨停（limit_times >= 1）才入池；昨日未涨停被排除。"""
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {"600001.SH": 2})  # 连板
    auction = _snap(_ns(9, 25), price=11.0, pre_close=10.0, amount=0.0, bid_p1=11.0, upper_limit=11.0)

    consecutive_auction.update_snapshot(
        "20260915", {"600001.SH": auction, "600002.SH": auction}  # 600002 无 daily_limit 行 → limit_times 0
    )
    rows = _read(path, "20260915")
    assert set(rows) == {"600001.SH"}
    assert rows["600001.SH"]["auction_pct"] == 10.0


def test_writer_freezes_auction_and_updates_live_only(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {"600001.SH": 1})
    consecutive_auction.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(9, 25), price=11.0, pre_close=10.0, amount=0.0, bid_p1=11.0, upper_limit=11.0)},
    )
    consecutive_auction.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(10, 0), price=11.5, pre_close=10.0, amount=1.0e8, bid_p1=11.5, upper_limit=11.0)},
    )
    row = _read(path, "20260915")["600001.SH"]
    assert row["time"] == "09:25:00"  # 冻结在首次入池
    assert row["price"] == 11.5
    assert row["auction_pct"] == 10.0  # 冻结在 09:25
    assert row["pct_chg"] == 15.0


def test_build_panels_merges_consecutive_auction(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {"600001.SH": 2})
    monkeypatch.setattr(sources, "panels_trade_date", lambda: "20260915")

    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)},
    )
    consecutive_auction.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(9, 25), price=11.0, pre_close=10.0, amount=0.0, bid_p1=11.0, upper_limit=11.0)},
    )
    _seed_seal_prob(path, "20260915", ["600488.SH", "600001.SH"])

    payload = broadcast.build_panels()
    tables = {t["id"]: t for group in payload["groups"][:3] for t in group["tables"]}
    assert tables["first_board_auction"]["count"] == 1
    assert tables["consecutive_auction"]["count"] == 1
    assert tables["consecutive_auction"]["rows"][0]["row_id"] == "600001.SH"

    row = tables["consecutive_auction"]["rows"][0]
    assert set(columns.FIELDS) <= set(row)
    assert row["auction_pct"] == 10.0  # 竞价表：取自己 <09:30 从实时行情冻结的值
