"""收盘快照表导入（`limit_up_first_log`）：口径、阈值、幂等。

钉死四件事：
1. 两张盘中表取并集，同一票取 `time` 最早的一行；
2. `price` / `pct_chg` 取快照**最新值**（= 收盘口径），`tick_time` 取首次入池时刻；
3. 只导入 `limit_up_v3.seal_prob >= 阈值` 的票；无分 / 低于阈值都跳过并计数；
4. `INSERT OR IGNORE` 幂等：重跑不产生重复行。
"""

import sqlite3

from app.audit.snapshot_import import (
    SKIP_BELOW_THRESHOLD,
    SKIP_NO_SCORE,
    build_records,
    import_limit_up_log_from_snapshots,
)
from app.persistence.schema import init_immutable_db

DATE = "20261211"
THRESHOLD = 0.837383


def _db(tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    return path


def _snapshot(path: str, table: str, code: str, *, time: str, price: float,
              pct: float, amount: float = 1e7) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        f"INSERT INTO {table} (trade_date, ts_code, time, pct_chg, amount, price) "
        "VALUES (?,?,?,?,?,?)",
        (DATE, code, time, pct, amount, price),
    )
    conn.commit()
    conn.close()


def _score(path: str, code: str, value: float | None, *, model_id: str = "limit_up_v3",
           version: str = "v1", input_ts: float | None = 1_760_000_000.0) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO model_score_latest "
        "(trade_date, ts_code, model_id, output_name, model_version, value, input_ts, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (DATE, code, model_id, "seal_prob", version, value, input_ts,
         "2026-12-11T15:00:00+08:00"),
    )
    conn.commit()
    conn.close()


def _basic(path: str, code: str, name: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("INSERT OR REPLACE INTO stock_basic (ts_code, name) VALUES (?,?)", (code, name))
    conn.commit()
    conn.close()


def _rows(path: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM limit_up_first_log WHERE trade_date = ? ORDER BY ts_code", (DATE,)
    ).fetchall()
    conn.close()
    return rows


def test_union_dedup_and_earliest_time(tmp_path):
    path = _db(tmp_path)
    # 同一票同时出现在两张表：取 time 最早的
    _snapshot(path, "first_board_intraday_snapshot", "600001.SH",
              time="09:35:12", price=11.0, pct=10.0)
    _snapshot(path, "consecutive_intraday_snapshot", "600001.SH",
              time="09:31:00", price=10.0, pct=5.0)
    _snapshot(path, "consecutive_intraday_snapshot", "600002.SH",
              time="10:00:00", price=22.0, pct=10.0)
    _basic(path, "600001.SH", "A公司")
    _basic(path, "600002.SH", "B公司")
    _score(path, "600001.SH", 0.95)
    _score(path, "600002.SH", 0.90)

    records, skipped = build_records(path, DATE, min_seal_prob=THRESHOLD)
    assert skipped == []
    assert [r["ts_code"] for r in records] == ["600001.SH", "600002.SH"]
    first = records[0]
    assert first["tick_time"] == "09:31:00"          # 最早入池时刻
    assert first["price"] == 10.0                    # 快照表里的最新值（此用例只插了一行）
    assert first["pct_chg"] == 5.0
    assert first["event_type"] == "first_touch"
    assert first["name"] == "A公司"
    assert first["score"] == 0.95
    assert first["upper_limit"] is None and first["pre_close"] is None


def test_threshold_and_missing_score_are_skipped(tmp_path):
    path = _db(tmp_path)
    _snapshot(path, "first_board_intraday_snapshot", "600001.SH",
              time="09:31:00", price=11.0, pct=10.0)
    _snapshot(path, "first_board_intraday_snapshot", "600002.SH",
              time="09:40:00", price=11.0, pct=10.0)
    _snapshot(path, "first_board_intraday_snapshot", "600003.SH",
              time="09:50:00", price=11.0, pct=10.0)
    _score(path, "600001.SH", 0.90)   # 过阈值
    _score(path, "600002.SH", 0.50)   # 低于阈值
    # 600003.SH 无分

    records, skipped = build_records(path, DATE, min_seal_prob=THRESHOLD)
    assert [r["ts_code"] for r in records] == ["600001.SH"]
    kinds = {row["ts_code"]: row["kind"] for row in skipped}
    assert kinds == {"600002.SH": SKIP_BELOW_THRESHOLD, "600003.SH": SKIP_NO_SCORE}


def test_no_threshold_keeps_every_row(tmp_path):
    path = _db(tmp_path)
    _snapshot(path, "first_board_intraday_snapshot", "600001.SH",
              time="09:31:00", price=11.0, pct=10.0)
    _snapshot(path, "consecutive_intraday_snapshot", "600002.SH",
              time="09:32:00", price=11.0, pct=10.0)
    _score(path, "600001.SH", 0.10)
    records, skipped = build_records(path, DATE, min_seal_prob=None)
    assert [r["ts_code"] for r in records] == ["600001.SH", "600002.SH"]
    assert skipped == []
    assert records[0]["score"] == 0.10
    assert records[1]["score"] is None


def test_import_writes_rows_and_is_idempotent(tmp_path):
    path = _db(tmp_path)
    _snapshot(path, "first_board_intraday_snapshot", "600001.SH",
              time="09:31:00", price=11.0, pct=10.0)
    _snapshot(path, "consecutive_intraday_snapshot", "600002.SH",
              time="09:35:00", price=22.0, pct=10.0)
    _basic(path, "600001.SH", "A公司")
    _score(path, "600001.SH", 0.95)
    _score(path, "600002.SH", 0.99)

    stats = import_limit_up_log_from_snapshots(
        db_path=path, trade_date=DATE, min_seal_prob=THRESHOLD
    )
    assert stats["written"] == 2 and stats["existing"] == 0

    rows = _rows(path)
    assert [(r["ts_code"], r["event_type"]) for r in rows] == [
        ("600001.SH", "first_touch"),
        ("600002.SH", "first_touch"),
    ]
    assert rows[0]["tick_time"] == "09:31:00"
    assert rows[0]["price"] == 11.0
    assert rows[0]["seal_prob"] == 0.95
    assert rows[0]["feature_count"] == 0
    assert rows[0]["features_text"]
    assert rows[0]["eval_mode"] == "event"  # 收盘填充（close_fill）之前是 event

    again = import_limit_up_log_from_snapshots(
        db_path=path, trade_date=DATE, min_seal_prob=THRESHOLD
    )
    assert again["written"] == 0 and again["existing"] == 2
    assert len(_rows(path)) == 2


def test_dry_run_does_not_write(tmp_path):
    path = _db(tmp_path)
    _snapshot(path, "first_board_intraday_snapshot", "600001.SH",
              time="09:31:00", price=11.0, pct=10.0)
    _score(path, "600001.SH", 0.95)
    stats = import_limit_up_log_from_snapshots(
        db_path=path, trade_date=DATE, min_seal_prob=THRESHOLD, dry_run=True
    )
    assert stats["candidates"] == 1 and stats["written"] == 0
    assert _rows(path) == []
