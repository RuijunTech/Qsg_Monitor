"""按交易日读库展示（`GET /board/panels` / `GET /board/dates`）：只读，不是回放。

口径（2026-12-02 与产品确认）：
- 日期列表来自**库里实际有看板数据**的交易日（降序，最近 30 个）；
- 历史视图 = 口径 B：**跳过封板概率门槛 / 已入板 latch / 竞价表冻结**，表里有多少行展示多少行；
- 今天的日期仍与实时同口径（走门槛）；
- 纯读：不写 latch、不改后端模式、不触发回放。
"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi import HTTPException

from app.board import _snapshot_common, prev_pool, sources
from app.board.broadcast import build_panels
from app.board.router import board_dates, board_panels
from app.persistence.schema import init_immutable_db

DATE = "20260105"  # 历史日（必然 ≠ 今天）
DATE2 = "20260106"
DATE3 = "20260107"


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    sources.invalidate_board_reads()
    _snapshot_common.reset_admitted_cache()
    # 「昨日池今日」会为历史日回退到 Tushare daily：测试里禁用（与本次改动无关）。
    monkeypatch.setattr(prev_pool, "metrics", lambda *a, **k: None)
    return path


def _seed(path: str, table: str, trade_date: str, code: str, time: str = "09:31:00") -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            f"INSERT OR REPLACE INTO {table} "
            "(trade_date, ts_code, time, pct_chg, amount, price) VALUES (?, ?, ?, ?, ?, ?)",
            (trade_date, code, time, 10.0, 1.0e8, 11.0),
        )
        conn.commit()
    finally:
        conn.close()
    sources.invalidate_board_reads()


def _table_rows(frame: dict, table_id: str) -> list[dict]:
    for group in frame["groups"]:
        for table in group["tables"]:
            if table["id"] == table_id:
                return table["rows"]
    raise AssertionError(f"表 {table_id} 不在帧里")


# ── 日期列表 ──────────────────────────────────────────────────────────────


def test_dates_lists_db_dates_desc_with_rows(db):
    _seed(db, "first_board_intraday_snapshot", DATE, "600001.SH")
    _seed(db, "first_board_intraday_snapshot", DATE, "600002.SH")
    _seed(db, "consecutive_intraday_snapshot", DATE2, "600003.SH")
    _seed(db, "consecutive_intraday_snapshot", DATE3, "600004.SH")

    payload = board_dates(limit=30)
    assert payload["today"] == sources.today()
    assert [(d["trade_date"], d["rows"]) for d in payload["dates"]] == [
        (DATE3, 1),
        (DATE2, 1),
        (DATE, 2),
    ]


def test_dates_honours_limit(db):
    for date in (DATE, DATE2, DATE3):
        _seed(db, "first_board_intraday_snapshot", date, f"60000{date[-1]}.SH")
    assert [d["trade_date"] for d in board_dates(limit=2)["dates"]] == [DATE3, DATE2]


# ── 历史帧：口径 B（不过门槛/latch/冻结）──────────────────────────────────


def test_history_frame_shows_rows_without_seal_prob(db):
    """历史：池表里的行照常展示（无封板概率也不隐藏）；实时口径仍按门槛过滤。"""
    _seed(db, "first_board_intraday_snapshot", DATE, "600001.SH")

    history = board_panels(DATE)
    assert [row["row_id"] for row in _table_rows(history, "first_board_intraday")] == ["600001.SH"]
    assert history["date"] == DATE

    live_rules = build_panels(DATE)  # 不带 show_all = 实时口径（门槛 0.8）
    assert _table_rows(live_rules, "first_board_intraday") == []


def test_today_keeps_live_thresholds(db):
    """显式请求“今天”时不套用历史全量口径（与实时一致）。"""
    today = sources.today()
    _seed(db, "first_board_intraday_snapshot", today, "600009.SH")
    assert _table_rows(board_panels(today), "first_board_intraday") == []


def test_history_frame_skips_auction_freeze(db):
    table = "first_board_auction_snapshot"
    _seed(db, table, DATE, "600010.SH")
    sources.save_auction_frozen(table, DATE, [])  # 当日已冻结且为空

    assert _table_rows(build_panels(DATE), "first_board_auction") == []  # 实时口径：冻结成员为空
    assert [row["row_id"] for row in _table_rows(board_panels(DATE), "first_board_auction")] == [
        "600010.SH"
    ]


def test_history_frame_does_not_write_latch(db, tmp_path):
    """历史读不写「已入板记档」（latch 关闭 → admit 不被调用）。"""
    _seed(db, "first_board_intraday_snapshot", DATE, "600001.SH")
    board_panels(DATE)
    assert list(tmp_path.glob("board_admitted_*.json")) == []


def test_panels_rejects_bad_date(db):
    with pytest.raises(HTTPException) as exc:
        board_panels("2026-01-05")
    assert exc.value.status_code == 400


# ── 封板概率兜底（口径 A）─────────────────────────────────────────────────


def _seed_model_score(path: str, trade_date: str, code: str, model_id: str, value: float) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO model_score_latest "
            "(trade_date, ts_code, model_id, output_name, value, updated_at) "
            "VALUES (?, ?, ?, 'seal_prob', ?, '2026-01-05T15:00:00+08:00')",
            (trade_date, code, model_id, value),
        )
        conn.commit()
    finally:
        conn.close()
    sources.invalidate_board_reads()


def _seed_strategy_score(path: str, trade_date: str, code: str, value: float) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO strategy_score "
            "(trade_date, ts_code, strategy_id, score, seal_prob, release_id, activation_seq, updated_at) "
            "VALUES (?, ?, 'limit_up_runner', 0.9, ?, 'r1', 1, '2026-01-05T15:00:00+08:00')",
            (trade_date, code, value),
        )
        conn.commit()
    finally:
        conn.close()
    sources.invalidate_board_reads()


def _column_label(frame: dict, key: str) -> str:
    return next(col["label"] for col in frame["columns"] if col["key"] == key)


def test_history_seal_prob_falls_back_to_old_model(db):
    """历史日：准入模型（测试库=limit_up_v1）无分时，按兜底链取 v2，并标注列名(v2)。"""
    _seed(db, "first_board_intraday_snapshot", DATE, "600001.SH")
    _seed_model_score(db, DATE, "600001.SH", "limit_up_v2", 0.55)
    admission = sources.load_admission_output()

    frame = board_panels(DATE)
    row = _table_rows(frame, "first_board_intraday")[0]
    assert row["seal_prob"] == 0.55
    assert row["model_values"][admission] == 0.55  # 值落到准入列上展示
    assert _column_label(frame, admission) == "封板概率(v2)"


def test_history_prefers_admission_model(db):
    """同日准入列有分时优先用准入列，列名不加后缀。"""
    _seed(db, "first_board_intraday_snapshot", DATE, "600001.SH")
    _seed_model_score(db, DATE, "600001.SH", "limit_up_v1", 0.91)
    _seed_model_score(db, DATE, "600001.SH", "limit_up_v2", 0.42)
    admission = sources.load_admission_output()

    frame = board_panels(DATE)
    row = _table_rows(frame, "first_board_intraday")[0]
    assert row["seal_prob"] == 0.91
    assert _column_label(frame, admission) == "封板概率"


def test_history_seal_prob_falls_back_to_strategy_score(db, monkeypatch):
    """连模型表都没有的日期：回落旧链路 strategy_score，列名标 (v1)。"""
    monkeypatch.setenv("QSG_SCORING_RUNTIME", "runner")  # 与 .env.dev 一致（读 release_id 行）
    _seed(db, "first_board_intraday_snapshot", DATE, "600001.SH")
    _seed_strategy_score(db, DATE, "600001.SH", 0.77)
    admission = sources.load_admission_output()

    frame = board_panels(DATE)
    row = _table_rows(frame, "first_board_intraday")[0]
    assert row["seal_prob"] == 0.77
    assert _column_label(frame, admission) == "封板概率(v1)"


def test_today_ignores_old_model_fallback(db):
    """“今天”仍只看准入列（旧模型兜底只作用于历史视图）。"""
    today = sources.today()
    _seed(db, "first_board_intraday_snapshot", today, "600009.SH")
    _seed_model_score(db, today, "600009.SH", "limit_up_v2", 0.9)

    frame = board_panels(today)
    assert _table_rows(frame, "first_board_intraday") == []
    assert _column_label(frame, sources.load_admission_output()) == "封板概率"
