"""不可变状态落库 schema 测试（TDD）。"""

import sqlite3

from app.persistence.schema import init_immutable_db


def test_init_creates_all_tables(tmp_path):
    db = tmp_path / "immutable.db"
    init_immutable_db(str(db))
    conn = sqlite3.connect(str(db))
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {
        "stock_basic",
        "daily_limit",
        "consecutive_board",
        "auction_limit",
        "seal_event",
        "kline_bar",
    } <= tables
    conn.close()


def test_init_is_idempotent(tmp_path):
    db = tmp_path / "immutable.db"
    init_immutable_db(str(db))
    init_immutable_db(str(db))  # 不抛异常


def test_migration_adds_lu_desc_to_legacy_stock_basic(tmp_path):
    """旧库（stock_basic 无 lu_desc）启动时自动补列，且保留已有行。"""
    db = tmp_path / "immutable.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE stock_basic (ts_code TEXT PRIMARY KEY, name TEXT, industry TEXT, list_status TEXT, updated_at TEXT)"
    )
    conn.execute("INSERT INTO stock_basic (ts_code, name) VALUES ('000001.SZ', '平安银行')")
    conn.commit()
    conn.close()

    init_immutable_db(str(db))

    conn = sqlite3.connect(str(db))
    columns = {r[1] for r in conn.execute("PRAGMA table_info(stock_basic)")}
    assert "lu_desc" in columns
    assert conn.execute("SELECT name FROM stock_basic WHERE ts_code='000001.SZ'").fetchone()[0] == "平安银行"
    conn.close()


def test_limit_up_log_is_event_table(tmp_path):
    """首次事件表按 (trade_date, ts_code, event_type) 唯一，支持同票同日两类事件。"""
    db = tmp_path / "immutable.db"
    init_immutable_db(str(db))
    conn = sqlite3.connect(str(db))
    try:
        pk = [
            row[1]
            for row in conn.execute("PRAGMA table_info(limit_up_first_log)")
            if row[5]
        ]
    finally:
        conn.close()
    assert pk == ["trade_date", "ts_code", "event_type"]
