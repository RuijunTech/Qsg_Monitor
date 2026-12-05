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
    _snapshot_common.reset_admitted_cache()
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
        "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at, release_id) "
        "VALUES (?,?,?,?,?,?,'test-release')",
        [(trade_date, code, "limit_up_v1", 50.0, prob, "2026-10-19T10:00:00+08:00") for code, prob in scores.items()],
    )
    conn.commit()
    conn.close()


def test_rows_below_seal_prob_threshold_are_hidden(db, monkeypatch):
    # 竞价表 >=09:20 的门槛是 0.70；本测试按全局 0.75 口径验证，显式覆盖。
    monkeypatch.setattr(_snapshot_common, "AUCTION_LATE_MIN_SEAL_PROB", 0.75)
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


def _drop_to(path: str, trade_date: str, code: str, prob: float | None) -> None:
    """模拟盘中概率回落（同一 (trade_date, ts_code, strategy) 覆盖写）。"""
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE strategy_score SET seal_prob = ? WHERE trade_date = ? AND ts_code = ?",
        (prob, trade_date, code),
    )
    conn.commit()
    conn.close()


def test_admitted_row_stays_after_prob_drops(db):
    """门槛只拦新进：已上过看板的行，概率跌到 0.3 / 变 None 也不能消失。"""
    _seed_snapshot(db, "first_board_auction_snapshot", "20261019", ["600001.SH", "600003.SH"])
    _seed_scores(db, "20261019", {"600001.SH": 0.80, "600003.SH": 0.20})
    first = first_board_auction.build_rows("20261019")
    assert [row["row_id"] for row in first] == ["600001.SH"]

    _drop_to(db, "20261019", "600001.SH", 0.30)
    rows = first_board_auction.build_rows("20261019")
    assert [row["row_id"] for row in rows] == ["600001.SH"]  # 仍在
    assert rows[0]["seal_prob"] == 0.30  # 读数照实（不冻结旧值）

    _drop_to(db, "20261019", "600001.SH", None)
    assert [row["row_id"] for row in first_board_auction.build_rows("20261019")] == ["600001.SH"]
    # 从没上过看板的 600003.SH 仍然被挡在外面
    assert "600003.SH" not in {row["row_id"] for row in first_board_auction.build_rows("20261019")}


def test_admitted_latch_survives_process_restart(db):
    """记档落盘：清进程内缓存（等价重启）后仍保留已展示的行。"""
    _seed_snapshot(db, "first_board_auction_snapshot", "20261019", ["600001.SH"])
    _seed_scores(db, "20261019", {"600001.SH": 0.90})
    assert [r["row_id"] for r in first_board_auction.build_rows("20261019")] == ["600001.SH"]

    _snapshot_common.reset_admitted_cache()
    _drop_to(db, "20261019", "600001.SH", 0.10)
    assert [r["row_id"] for r in first_board_auction.build_rows("20261019")] == ["600001.SH"]


def test_admitted_latch_is_per_trade_date(db):
    """记档按交易日隔离：新的一天不继承昨天已展示的行。"""
    _seed_snapshot(db, "first_board_auction_snapshot", "20261019", ["600001.SH"])
    _seed_snapshot(db, "first_board_auction_snapshot", "20261020", ["600001.SH"])
    _seed_scores(db, "20261019", {"600001.SH": 0.90})
    _seed_scores(db, "20261020", {"600001.SH": 0.10})
    assert len(first_board_auction.build_rows("20261019")) == 1
    assert first_board_auction.build_rows("20261020") == []


def test_latch_can_be_disabled(db, monkeypatch):
    """灰度开关关闭时退回旧行为（跌破门槛即从看板消失）。"""
    monkeypatch.setattr(_snapshot_common, "ADMITTED_LATCH_ENABLED", False)
    _seed_snapshot(db, "first_board_auction_snapshot", "20261019", ["600001.SH"])
    _seed_scores(db, "20261019", {"600001.SH": 0.90})
    assert len(first_board_auction.build_rows("20261019")) == 1
    _drop_to(db, "20261019", "600001.SH", 0.10)
    assert first_board_auction.build_rows("20261019") == []
