"""看板展示门槛：seal_prob < 0.75（或无分）的行不出现；翘板模式豁免。"""

import sqlite3

import pytest

from app.board import _snapshot_common, first_board_auction, tipping_mode
from app.persistence.schema import init_immutable_db


@pytest.fixture
def db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    monkeypatch.setenv("QSG_SCORING_RUNTIME", "in_process")
    _snapshot_common.set_st_codes("", [])
    return path


def _seed_snapshot(path: str, table: str, trade_date: str, codes: list[str]) -> None:
    conn = sqlite3.connect(path)
    conn.executemany(
        f"INSERT INTO {table} "
        "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [(trade_date, code, "10:00:00", 10.0, 1.0e7, 11.0, 10.0, 1.0e7) for code in codes],
    )
    conn.commit()
    conn.close()


def _seed_scores(path: str, trade_date: str, scores: dict[str, float | None]) -> None:
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO strategy_score "
        "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        [(trade_date, code, "limit_up_v1", 50.0, prob, "2026-10-19T10:00:00+08:00") for code, prob in scores.items()],
    )
    conn.commit()
    conn.close()


def test_rows_below_seal_prob_threshold_are_hidden(db):
    _seed_snapshot(
        db,
        "first_board_auction_snapshot",
        "20261019",
        ["600001.SH", "600002.SH", "600003.SH", "600004.SH"],
    )
    _seed_scores(
        db,
        "20261019",
        {
            "600001.SH": 0.80,  # >= 0.75 → 展示
            "600002.SH": 0.75,  # 恰好等于门槛 → 展示
            "600003.SH": 0.7499,  # 低于门槛 → 隐藏
            "600004.SH": None,  # 尚未出分 → 隐藏
        },
    )
    rows = first_board_auction.build_rows("20261019")
    assert [row["row_id"] for row in rows] == ["600001.SH", "600002.SH"]
    assert all(row["seal_prob"] >= 0.75 for row in rows)


def test_tipping_mode_is_exempt_from_seal_prob_threshold(db):
    _seed_snapshot(
        db,
        "tipping_mode_snapshot",
        "20261019",
        ["600001.SH", "600003.SH"],
    )
    _seed_scores(db, "20261019", {"600001.SH": 0.80, "600003.SH": 0.20})
    rows = tipping_mode.build_rows("20261019")
    assert [row["row_id"] for row in rows] == ["600001.SH", "600003.SH"]
