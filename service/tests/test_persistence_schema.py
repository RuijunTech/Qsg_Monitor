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
