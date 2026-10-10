import sqlite3

import pytest

from app.score.repository import BOARD_TABLES, ScoreRepository
from app.score.types import ScorePrediction


def _score_db(tmp_path):
    path = tmp_path / "immutable.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE strategy_score ("
        "trade_date TEXT, ts_code TEXT, strategy_id TEXT, score REAL, "
        "seal_prob REAL, updated_at TEXT, "
        "PRIMARY KEY(trade_date, ts_code, strategy_id))"
    )
    conn.commit()
    conn.close()
    return path


def _board_db(tmp_path):
    path = _score_db(tmp_path)
    conn = sqlite3.connect(path)
    for table in BOARD_TABLES:
        conn.execute(f"CREATE TABLE {table} (trade_date TEXT, ts_code TEXT)")
    conn.commit()
    conn.close()
    return path


def test_upsert_is_idempotent_and_updates_conflict(tmp_path):
    repo = ScoreRepository(_score_db(tmp_path))
    prediction = ScorePrediction("600000.SH", 88.0, 0.76)

    assert repo.upsert_scores("20261010", "limit_up_v1", [prediction]) == 1
    assert repo.upsert_scores("20261010", "limit_up_v1", [prediction]) == 1
    updated = ScorePrediction("600000.SH", 90.0, 0.8)
    assert repo.upsert_scores("20261010", "limit_up_v1", [updated]) == 1

    conn = sqlite3.connect(repo.db_path)
    assert conn.execute("SELECT COUNT(*) FROM strategy_score").fetchone()[0] == 1
    assert conn.execute(
        "SELECT ts_code, strategy_id, score, seal_prob FROM strategy_score"
    ).fetchone() == ("600000.SH", "limit_up_v1", 90.0, 0.8)
    conn.close()


def test_board_pool_is_union_of_six_tables(tmp_path):
    path = _board_db(tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO first_board_intraday_snapshot VALUES ('20261010', '000001.SZ')"
    )
    conn.execute(
        "INSERT INTO capacity_mode_snapshot VALUES ('20261010', '600000.SH')"
    )
    conn.execute(
        "INSERT INTO tipping_mode_snapshot VALUES ('20260909', '999999.SZ')"
    )
    conn.commit()
    conn.close()

    assert ScoreRepository(path).board_pool("20261010") == {
        "000001.SZ",
        "600000.SH",
    }


def test_board_tables_may_be_missing_while_score_schema_exists(tmp_path):
    assert ScoreRepository(_score_db(tmp_path)).board_pool("20261010") == set()


def test_missing_database_is_an_error_not_an_empty_pool(tmp_path):
    repo = ScoreRepository(tmp_path / "missing.db")

    with pytest.raises(FileNotFoundError):
        repo.board_pool("20261010")
