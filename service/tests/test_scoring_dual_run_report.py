"""P6-01：双跑对照日报。"""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import scoring_dual_run_report as report  # noqa: E402


def _db(tmp_path, rows):
    path = tmp_path / "immutable.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE strategy_score (trade_date TEXT, ts_code TEXT, strategy_id TEXT, "
        "score REAL, seal_prob REAL, updated_at TEXT, release_id TEXT, task_id TEXT, "
        "activation_seq INTEGER NOT NULL DEFAULT 0, "
        "PRIMARY KEY(trade_date, ts_code, strategy_id))"
    )
    conn.executemany(
        "INSERT INTO strategy_score VALUES (?,?,?,?,?,?,?,?,?)", rows
    )
    conn.commit()
    conn.close()
    return str(path)


def test_report_consistency_and_diff(tmp_path):
    db = _db(
        tmp_path,
        [
            ("20261018", "000001.SZ", "limit_up", 0.9, 0.8, "t", None, None, 0),
            ("20261018", "000002.SZ", "limit_up", 0.5, 0.5, "t", None, None, 0),
            ("20261018", "000001.SZ", "limit_up_runner", 0.905, 0.81, "t", "REL2", "T2", 2),
            ("20261018", "000002.SZ", "limit_up_runner", 0.9, 0.5, "t", "REL2", "T2", 2),
            ("20261018", "000003.SZ", "limit_up_runner", 0.7, 0.7, "t", "REL2", "T2", 2),
        ],
    )
    result = report.build_report(
        db, "20261018", None, "REL2", "limit_up", "limit_up_runner"
    )
    assert result["compared"] == 2
    assert result["consistent"] == 1
    assert result["missing_old"] == 1
    assert result["diff"][0]["ts_code"] == "000002.SZ"
    assert result["consistency"] == 0.5
    assert result["alert"] is True


def test_report_empty_is_not_alert(tmp_path):
    db = _db(tmp_path, [])
    result = report.build_report(db, "20261018", None, "REL2")
    assert result["compared"] == 0
    assert result["alert"] is False
