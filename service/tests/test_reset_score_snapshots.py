"""回放切换时清空当日分数（避免用实盘/上次回放的收盘分数做 lookahead）。"""

import sqlite3

from app.board import sources
from app.persistence.schema import init_immutable_db


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def test_reset_score_snapshots_only_target_date(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO model_score_latest "
        "(trade_date, ts_code, model_id, output_name, model_version, value, input_ts, produced_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        [
            ("20261124", "600001.SH", "limit_up_v2", "seal_prob", "v1", 0.8, 1, 1, "t"),
            ("20261123", "600001.SH", "limit_up_v2", "seal_prob", "v1", 0.8, 1, 1, "t"),
        ],
    )
    conn.executemany(
        "INSERT INTO strategy_score "
        "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at, release_id) "
        "VALUES (?,?,?,?,?,?,'test-release')",
        [
            ("20261124", "600001.SH", "limit_up_v1", 50.0, 0.8, "t"),
            ("20261123", "600001.SH", "limit_up_v1", 50.0, 0.8, "t"),
        ],
    )
    conn.commit()
    conn.close()

    deleted = sources.reset_score_snapshots("20261124")
    assert deleted == 2

    conn = sqlite3.connect(path)
    for table in ("model_score_latest", "strategy_score"):
        assert conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE trade_date='20261124'"
        ).fetchone()[0] == 0
        assert conn.execute(
            f"SELECT COUNT(*) FROM {table} WHERE trade_date='20261123'"
        ).fetchone()[0] == 1
    conn.close()


def test_reset_score_snapshots_is_idempotent_and_safe(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    assert sources.reset_score_snapshots("20261124") == 0
    assert sources.reset_score_snapshots("") == 0
