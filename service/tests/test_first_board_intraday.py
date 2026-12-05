"""首板盘中03：表结构 + 实时视图写入规则（满足即 UPSERT / 不满足即 DELETE）。"""

import sqlite3

from app.board import _snapshot_common, columns, first_board_intraday, sources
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
        "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at, release_id) "
        "VALUES (?,?,?,?,?,?,'test-release')",
        [(trade_date, code, "limit_up_v1", 50.0, prob, "2026-09-15T10:00:00+08:00") for code in codes],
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
            "SELECT * FROM first_board_intraday_snapshot WHERE trade_date = ?", (trade_date,)
        )
    }
    conn.close()
    return rows


def test_schema_creates_first_board_intraday_snapshot(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(first_board_intraday_snapshot)")}
    conn.close()
    assert {"trade_date", "ts_code", "time", "pct_chg", "amount", "price", "auction_pct", "auction_amount"} <= cols


def test_writer_ignores_pre_auction_ticks(monkeypatch, tmp_path):
    """<09:30 是竞价表的窗口，盘中表一个字节都不动。"""
    path = _db(monkeypatch, tmp_path)
    snap = _snap(_ns(9, 25), price=11.0, pre_close=10.0, amount=0.0, upper_limit=11.0)
    first_board_intraday.update_snapshot("20260915", {"600001.SH": snap})
    assert _read(path, "20260915") == {}


def test_writer_upserts_at_limit_and_keeps_below(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    at_limit = _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=1.5e8, upper_limit=11.0)
    first_board_intraday.update_snapshot("20260915", {"600001.SH": at_limit})
    rows = _read(path, "20260915")
    assert set(rows) == {"600001.SH"}
    assert rows["600001.SH"]["pct_chg"] == 10.0
    assert rows["600001.SH"]["auction_pct"] is None  # 预留列不填

    # 炸板（价格跌破涨停价）→ 不再移除，保留并继续更新实时列
    below = _snap(_ns(10, 5), price=10.8, pre_close=10.0, amount=2.0e8, upper_limit=11.0)
    first_board_intraday.update_snapshot("20260915", {"600001.SH": below})
    rows = _read(path, "20260915")
    assert set(rows) == {"600001.SH"}
    assert rows["600001.SH"]["time"] == "10:00:00"  # 冻结在首次入池
    assert rows["600001.SH"]["price"] == 10.8
    assert rows["600001.SH"]["pct_chg"] == 8.0
    assert rows["600001.SH"]["amount"] == 2.0e8


def test_writer_skips_prev_limit_stock(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {"600001.SH": 2})  # 昨日连板 → 排除
    snap = _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=0.0, upper_limit=11.0)
    first_board_intraday.update_snapshot("20260915", {"600001.SH": snap})
    assert _read(path, "20260915") == {}


def test_writer_does_not_delete_missing_slot(monkeypatch, tmp_path):
    """无 shm 槽的票不主动删（避免误删）。"""
    path = _db(monkeypatch, tmp_path)
    at_limit = _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=0.0, upper_limit=11.0)
    first_board_intraday.update_snapshot("20260915", {"600001.SH": at_limit})
    first_board_intraday.update_snapshot("20260915", {"600002.SH": at_limit})  # 600001 不在本次快照里
    assert set(_read(path, "20260915")) == {"600001.SH", "600002.SH"}


def test_build_panels_only_fills_intraday_table(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    first_board_intraday.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=1.5e8, upper_limit=11.0)},
    )
    _seed_seal_prob(path, "20260915", ["600001.SH"])
    result = first_board_intraday.build_panels("20260915")
    assert "market_time" not in result and "session" not in result
    assert [group["id"] for group in result["groups"]] == [
        "user_strategy", "first", "consecutive", "capacity", "news"
    ]

    tables = {t["id"]: t for group in result["groups"] if group["id"] != "news" for t in group["tables"]}
    assert tables["first_board_intraday"]["count"] == 1
    assert tables["first_board_auction"]["count"] == 0
    assert result["groups"][-1]["tables"][0]["rows"] == []

    row = tables["first_board_intraday"]["rows"][0]
    assert set(columns.FIELDS) <= set(row)
    assert row["time"] == "10:00:00"
    assert row["auction_pct"] is None and row["auction_amount"] is None


def test_intraday_rows_take_auction_columns_from_auction_limit(monkeypatch, tmp_path):
    """盘中表自身 auction 列为空时，从全市场 09:25 竞价快照 `auction_limit` 取。"""
    path = _db(monkeypatch, tmp_path)
    first_board_intraday.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=1.5e8, upper_limit=11.0)},
    )
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO auction_limit (trade_date, ts_code, bid_p, bid_v, upper_limit, time, pre_close, pct_chg, amount) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("20260915", "600001.SH", 11.0, 100, 11.0, "09:25:00", 10.0, 10.0, 2.5e7),
    )
    conn.commit()
    conn.close()
    # 写 `auction_limit` 后必须清跨轮次缓存（生产侧由 persist_auction_snapshot 负责，
    # 见 sources.invalidate_board_reads 的约定）；否则盘中表写入路径刚缓存的空结果会遮蔽这一行。
    sources.invalidate_board_reads()
    _seed_seal_prob(path, "20260915", ["600001.SH"])

    result = first_board_intraday.build_panels("20260915")
    rows = {t["id"]: t for group in result["groups"][:3] for t in group["tables"]}["first_board_intraday"]["rows"]
    assert rows[0]["auction_pct"] == 10.0
    assert rows[0]["auction_amount"] == 2.5e7


def test_first_board_intraday_uses_080_entry_threshold(monkeypatch, tmp_path):
    """首板盘中：新进列表要求 seal_prob >= 0.8。"""
    path = _db(monkeypatch, tmp_path)
    monkeypatch.setattr(_snapshot_common, "ADMITTED_LATCH_ENABLED", False)
    monkeypatch.setattr(_snapshot_common, "INTRADAY_MIN_SEAL_PROB", 0.8)

    first_board_intraday.update_snapshot(
        "20260915",
        {
            "600001.SH": _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=1.0e8, upper_limit=11.0),
            "600002.SH": _snap(_ns(10, 1), price=11.0, pre_close=10.0, amount=1.0e8, upper_limit=11.0),
        },
    )
    _seed_seal_prob(path, "20260915", ["600001.SH"], 0.79)
    _seed_seal_prob(path, "20260915", ["600002.SH"], 0.81)

    rows = first_board_intraday.build_rows("20260915")
    assert {row["row_id"] for row in rows} == {"600002.SH"}
