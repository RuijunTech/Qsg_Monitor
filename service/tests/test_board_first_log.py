"""``/board/limit-up-log*``：按交易日只读展示首次触板/炸板日志。"""

from __future__ import annotations

import sqlite3

import pytest
from fastapi import HTTPException

from app.board import first_log, sources
from app.board.router import limit_up_log, limit_up_log_dates, limit_up_log_features
from app.persistence.limit_up_log import (
    EVENT_FIRST_BREAK,
    EVENT_FIRST_TOUCH,
    write_limit_up_log,
)
from app.persistence.schema import init_immutable_db

DATE = "20261208"
DATE2 = "20261207"


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _record(
    ts_code: str,
    tick_time: str,
    event_type: str = EVENT_FIRST_TOUCH,
    trade_date: str = DATE,
    name: str = "测试股",
) -> dict:
    return {
        "event_type": event_type,
        "trade_date": trade_date,
        "ts_code": ts_code,
        "name": name,
        "tick_time": tick_time,
        "price": 11.0,
        "upper_limit": 11.0,
        "pre_close": 10.0,
        "pct_chg": 10.0,
        "model_id": "limit_up_v3",
        "model_version": "v1",
        "score": 0.85,
        "feature_count": 2,
        "feature_missing": 0,
        "features": {"a": 1.0, "b": 2.0},
    }


def _seed(path: str, *records: dict) -> None:
    for record in records:
        assert write_limit_up_log(path, record) is True


# ── 日期列表 ──────────────────────────────────────────────────────────────


def test_dates_lists_log_days_desc_with_event_counts(db):
    _seed(
        db,
        _record("600001.SH", "09:31:00", trade_date=DATE2),
        _record("600002.SH", "09:31:00"),
        _record("600002.SH", "10:00:00", event_type=EVENT_FIRST_BREAK),
    )

    payload = limit_up_log_dates(limit=30)
    assert payload["today"] == sources.today()
    assert payload["dates"] == [
        {"trade_date": DATE, "rows": 2, "first_touch": 1, "first_break": 1},
        {"trade_date": DATE2, "rows": 1, "first_touch": 1, "first_break": 0},
    ]


def test_dates_honours_limit(db):
    _seed(
        db,
        _record("600001.SH", "09:31:00", trade_date=DATE2),
        _record("600002.SH", "09:31:00"),
    )
    assert [d["trade_date"] for d in limit_up_log_dates(limit=1)["dates"]] == [DATE]


def test_missing_db_returns_empty(tmp_path, monkeypatch):
    monkeypatch.setenv("IMMUTABLE_DB", str(tmp_path / "nope.db"))
    assert first_log.log_dates() == []
    assert first_log.log_rows(DATE)["rows"] == []
    assert first_log.log_features(DATE, "600001.SH", EVENT_FIRST_TOUCH) is None


# ── 日志行 ────────────────────────────────────────────────────────────────


def test_rows_ordered_by_tick_time_with_summary(db):
    _seed(
        db,
        _record("600002.SH", "09:35:00"),
        _record("600001.SH", "09:30:01"),
        _record("600001.SH", "10:15:00", event_type=EVENT_FIRST_BREAK),
        _record("600003.SH", "09:31:00", trade_date=DATE2),
    )

    payload = limit_up_log(DATE, collapse=False)
    assert payload["date"] == DATE
    assert [(r["ts_code"], r["event_type"]) for r in payload["rows"]] == [
        ("600001.SH", EVENT_FIRST_TOUCH),
        ("600002.SH", EVENT_FIRST_TOUCH),
        ("600001.SH", EVENT_FIRST_BREAK),
    ]
    assert payload["summary"] == {
        "rows": 3,
        "raw_rows": 3,
        "first_touch": 2,
        "first_break": 1,
        "merged": 0,
        "filtered_out": 0,
        "excluded_st": 0,
        "min_seal_prob": None,
    }
    # 列表接口不带 249 参数文本
    assert "features_text" not in payload["rows"][0]


def test_rows_collapse_one_per_stock_and_merge_break(db):
    """默认按股票去重：同一票的触板+炸板合并成一行，炸板信息落 break_* 字段。"""
    _seed(
        db,
        _record("600001.SH", "09:30:01"),
        _record("600001.SH", "10:15:00", event_type=EVENT_FIRST_BREAK),
        _record("600002.SH", "09:35:00"),
    )

    payload = limit_up_log(DATE)  # 默认 collapse=True
    assert [(r["ts_code"], r["event_type"]) for r in payload["rows"]] == [
        ("600001.SH", EVENT_FIRST_TOUCH),
        ("600002.SH", EVENT_FIRST_TOUCH),
    ]
    assert payload["rows"][0]["break_tick_time"] == "10:15:00"
    assert payload["rows"][1]["break_tick_time"] is None
    assert payload["summary"] == {
        "rows": 2,
        "raw_rows": 3,
        "first_touch": 2,
        "first_break": 1,
        "merged": 1,
        "filtered_out": 0,
        "excluded_st": 0,
        "min_seal_prob": None,
    }


def test_rows_collapse_keeps_earliest_event(db):
    """同一票只保留最早一条（即便炸板行先落库，也不按插入顺序选）。"""
    _seed(
        db,
        _record("600001.SH", "10:15:00", event_type=EVENT_FIRST_BREAK),
        _record("600001.SH", "09:30:01"),
    )
    rows = limit_up_log(DATE)["rows"]
    assert len(rows) == 1
    assert rows[0]["event_type"] == EVENT_FIRST_TOUCH
    assert rows[0]["tick_time"] == "09:30:01"


def test_rows_filter_by_min_seal_prob(db):
    """封板概率阈值：>= 阈值保留；低于阈值/缺失的滤掉，summary 记录过滤行数。"""
    _seed(
        db,
        _record("600001.SH", "09:30:01"),                      # 0.85
        _record("600002.SH", "09:31:01"),                      # 0.85
        _record("600003.SH", "09:32:01"),                      # 0.85
    )
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "UPDATE limit_up_first_log SET seal_prob = 0.9 WHERE ts_code = '600001.SH'"
        )
        conn.execute(
            "UPDATE limit_up_first_log SET seal_prob = 0.8 WHERE ts_code = '600002.SH'"
        )
        conn.execute(
            "UPDATE limit_up_first_log SET seal_prob = NULL WHERE ts_code = '600003.SH'"
        )
        conn.commit()
    finally:
        conn.close()

    payload = limit_up_log(DATE, min_seal_prob=0.833)
    assert [r["ts_code"] for r in payload["rows"]] == ["600001.SH"]
    assert payload["summary"]["rows"] == 1
    assert payload["summary"]["filtered_out"] == 2
    assert payload["summary"]["min_seal_prob"] == 0.833


def test_rows_have_expected_fields(db):
    _seed(db, _record("600001.SH", "09:30:01"))
    row = limit_up_log(DATE)["rows"][0]
    assert row["name"] == "测试股"
    assert row["model_id"] == "limit_up_v3"
    assert row["seal_prob"] == pytest.approx(0.85)
    assert row["tick_ns"] is not None


def test_empty_date_returns_empty_payload(db):
    payload = limit_up_log(DATE2)
    assert payload == {
        "date": DATE2,
        "rows": [],
        "summary": {
            "rows": 0,
            "raw_rows": 0,
            "first_touch": 0,
            "first_break": 0,
            "merged": 0,
            "filtered_out": 0,
            "excluded_st": 0,
            "min_seal_prob": None,
        },
    }


def test_invalid_date_rejected(db):
    with pytest.raises(HTTPException) as exc:
        limit_up_log("2026-12-08")
    assert exc.value.status_code == 400


# ── 249 参数明细 ──────────────────────────────────────────────────────────


def test_features_returned_on_demand(db):
    _seed(db, _record("600001.SH", "09:30:01"))
    payload = limit_up_log_features(DATE, "600001.SH", EVENT_FIRST_TOUCH)
    assert payload is not None
    assert payload["features"] == {"a": 1.0, "b": 2.0}
    assert payload["feature_count"] == 2


def test_features_null_when_text_missing(db):
    _seed(db, _record("600001.SH", "09:30:01"))
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "UPDATE limit_up_first_log SET features_text = NULL "
            "WHERE trade_date = ? AND ts_code = ?",
            (DATE, "600001.SH"),
        )
        conn.commit()
    finally:
        conn.close()
    payload = limit_up_log_features(DATE, "600001.SH", EVENT_FIRST_TOUCH)
    assert payload is not None
    assert payload["features"] is None


def test_features_404_for_unknown_row(db):
    with pytest.raises(HTTPException) as exc:
        limit_up_log_features(DATE, "600001.SH", EVENT_FIRST_TOUCH)
    assert exc.value.status_code == 404


# ── 排除名称中带 ST ────────────────────────────────────────────────────────


def test_rows_exclude_st_names(db):
    """名称带 ST 的行不返回（库内仍保留），summary 记录被排除条数。"""
    _seed(
        db,
        _record("600001.SH", "09:31:00", name="正常股份"),
        _record("600002.SH", "09:32:00", name="*ST测试"),
        _record("600003.SH", "09:33:00", name="ST测试"),
        _record("600003.SH", "10:00:00", event_type=EVENT_FIRST_BREAK, name="XD*ST测试"),
    )
    payload = limit_up_log(DATE, collapse=False, min_seal_prob=None)
    assert [row["ts_code"] for row in payload["rows"]] == ["600001.SH"]
    assert payload["summary"]["excluded_st"] == 3
    assert payload["summary"]["raw_rows"] == 1
    assert payload["summary"]["first_touch"] == 1
    assert payload["summary"]["first_break"] == 0

    # 库里仍在（只读侧过滤）
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM limit_up_first_log WHERE name LIKE '%ST%'"
        ).fetchone()[0] == 3
    finally:
        conn.close()


def test_rows_st_filter_applies_before_collapse(db):
    """同名 ST 票的触板+炸板都被滤掉，不参与合并。"""
    _seed(
        db,
        _record("600004.SH", "09:31:00", name="*ST测试"),
        _record("600004.SH", "10:00:00", event_type=EVENT_FIRST_BREAK, name="*ST测试"),
        _record("600005.SH", "09:35:00", name="正常股份"),
    )
    payload = limit_up_log(DATE, collapse=True, min_seal_prob=None)
    assert [row["ts_code"] for row in payload["rows"]] == ["600005.SH"]
    assert payload["summary"]["merged"] == 0
    assert payload["summary"]["excluded_st"] == 2


def test_dates_exclude_st_names(db):
    _seed(
        db,
        _record("600001.SH", "09:31:00", name="正常股份"),
        _record("600002.SH", "09:32:00", name="ST测试"),
        _record("600003.SH", "09:33:00", trade_date=DATE2, name="*ST测试"),
    )
    payload = limit_up_log_dates(limit=30)
    assert payload["dates"] == [
        {"trade_date": DATE, "rows": 1, "first_touch": 1, "first_break": 0},
    ]


def test_features_404_for_st_row(db):
    _seed(db, _record("600006.SH", "09:31:00", name="*ST测试"))
    with pytest.raises(HTTPException) as exc:
        limit_up_log_features(DATE, "600006.SH", EVENT_FIRST_TOUCH)
    assert exc.value.status_code == 404
