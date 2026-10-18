"""P4-03：`strategy_score` 增列迁移与旧行兼容。"""

import sqlite3

from app.persistence.schema import init_immutable_db


def test_fresh_schema_has_trace_columns(tmp_path):
    db = tmp_path / "immutable.db"
    init_immutable_db(str(db))
    conn = sqlite3.connect(db)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(strategy_score)")}
    finally:
        conn.close()
    assert {"release_id", "task_id", "activation_seq"} <= columns


def test_old_rows_stay_readable_after_migration(tmp_path):
    db = tmp_path / "immutable.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE strategy_score (trade_date TEXT, ts_code TEXT, strategy_id TEXT, "
        "score REAL, seal_prob REAL, updated_at TEXT, PRIMARY KEY(trade_date, ts_code, strategy_id))"
    )
    conn.execute(
        "INSERT INTO strategy_score VALUES ('20261018','600000.SH','limit_up',0.8,0.7,'t')"
    )
    conn.commit()
    conn.close()

    init_immutable_db(str(db))
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM strategy_score").fetchone()
        assert row["score"] == 0.8
        assert row["release_id"] is None
        assert row["activation_seq"] == 0
        init_immutable_db(str(db))  # 幂等
    finally:
        conn.close()
