"""连板竞价05：与首板竞价01 对称，唯一差别是池判据「昨日涨停（limit_times >= 1）」。"""

import sqlite3

from app.board import _snapshot_common, broadcast, columns, consecutive_auction, first_board_auction, sources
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


def test_consecutive_auction_entry_starts_at_0915(monkeypatch, tmp_path):
    """连板竞价与首板竞价一致：09:15:00 起判定入池。"""
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {"600001.SH": 1})

    before = _snap(_ns(9, 14, 59), price=0.0, pre_close=10.0, amount=0.0, bid_p1=11.0, upper_limit=11.0)
    consecutive_auction.update_snapshot("20260915", {"600001.SH": before})
    assert _read(path, "20260915") == {}

    at_start = _snap(_ns(9, 15), price=0.0, pre_close=10.0, amount=0.0, bid_p1=11.0, upper_limit=11.0)
    consecutive_auction.update_snapshot("20260915", {"600001.SH": at_start})
    rows = _read(path, "20260915")
    assert set(rows) == {"600001.SH"}
    assert rows["600001.SH"]["time"] == "09:15:00"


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


def test_consecutive_auction_time_based_seal_prob_threshold(monkeypatch, tmp_path):
    """连板竞价与首板竞价一致：09:15–09:20 用 0.82，>=09:20 用 0.70。"""
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {code: 1 for code in [
        "600001.SH", "600002.SH", "600003.SH", "600004.SH"
    ]})
    monkeypatch.setattr(_snapshot_common, "ADMITTED_LATCH_ENABLED", False)
    monkeypatch.setattr(_snapshot_common, "AUCTION_EARLY_MIN_SEAL_PROB", 0.82)
    monkeypatch.setattr(_snapshot_common, "AUCTION_LATE_MIN_SEAL_PROB", 0.70)

    early = _snap(_ns(9, 16), price=0.0, pre_close=10.0, amount=0.0, bid_p1=11.0, upper_limit=11.0)
    late = _snap(_ns(9, 21), price=0.0, pre_close=10.0, amount=0.0, bid_p1=11.0, upper_limit=11.0)
    consecutive_auction.update_snapshot(
        "20260915",
        {
            "600001.SH": early,   # 0.75，早盘低 -> 隐藏
            "600002.SH": early,   # 0.85，早盘高 -> 展示
            "600003.SH": late,    # 0.65，晚盘低 -> 隐藏
            "600004.SH": late,    # 0.75，晚盘达标 -> 展示
        },
    )
    _seed_seal_prob(path, "20260915", ["600001.SH"], 0.75)
    _seed_seal_prob(path, "20260915", ["600002.SH"], 0.85)
    _seed_seal_prob(path, "20260915", ["600003.SH"], 0.65)
    _seed_seal_prob(path, "20260915", ["600004.SH"], 0.75)

    rows = consecutive_auction.build_rows("20260915")
    assert {row["row_id"] for row in rows} == {"600002.SH", "600004.SH"}


def test_consecutive_auction_freeze_at_0930_keeps_membership(monkeypatch, tmp_path):
    """连板竞价 09:30 冻结：后续新增/分数下降都不改变展示成员。"""
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {"600001.SH": 1, "600002.SH": 1})
    monkeypatch.setattr(_snapshot_common, "ADMITTED_LATCH_ENABLED", False)
    monkeypatch.setattr(_snapshot_common, "AUCTION_EARLY_MIN_SEAL_PROB", 0.82)
    monkeypatch.setattr(_snapshot_common, "AUCTION_LATE_MIN_SEAL_PROB", 0.70)

    early = _snap(_ns(9, 16), price=0.0, pre_close=10.0, amount=0.0, bid_p1=11.0, upper_limit=11.0)
    consecutive_auction.update_snapshot("20260915", {"600001.SH": early})
    _seed_seal_prob(path, "20260915", ["600001.SH"], 0.90)
    _snapshot_common.freeze_auction_tables("20260915")

    late = _snap(_ns(9, 25), price=0.0, pre_close=10.0, amount=0.0, bid_p1=11.0, upper_limit=11.0)
    consecutive_auction.update_snapshot("20260915", {"600002.SH": late})
    _seed_seal_prob(path, "20260915", ["600002.SH"], 0.99)

    rows = consecutive_auction.build_rows("20260915")
    assert {row["row_id"] for row in rows} == {"600001.SH"}
