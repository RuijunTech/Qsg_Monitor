"""收盘填充：只 UPDATE、幂等、以及"用收盘快照覆盖 249 参数与分数"。"""

from __future__ import annotations

import json
import sqlite3

import pytest

from app.audit.close_fill import features_from_row, fill_limit_up_log_from_snapshot
from app.persistence.limit_up_log import (
    EVENT_FIRST_BREAK,
    EVENT_FIRST_TOUCH,
    TABLE,
    EVAL_MODE_CLOSE,
    EVAL_MODE_EVENT,
    update_limit_up_log_close,
    write_limit_up_log,
)
from app.persistence.schema import init_immutable_db
from app.runner.factor_snapshot import FactorReading, FactorValue
from app.score.pkl249.feature_map import SPECS

DATE = "20261204"


def _db(tmp_path):
    path = tmp_path / "immutable.db"
    init_immutable_db(path)
    return path


def _record(code="600001.SH", event=EVENT_FIRST_TOUCH, tick_time="09:31:00.000"):
    return {
        "event_type": event,
        "trade_date": DATE,
        "ts_code": code,
        "name": "测试",
        "tick_time": tick_time,
        "price": 5.84,
        "upper_limit": 5.84,
        "pre_close": 5.31,
        "pct_chg": 9.98,
        "model_id": "limit_up_v3",
        "model_version": "v1",
        "score": None,
        "feature_ts_event_ns": None,
        "eval_mode": EVAL_MODE_EVENT,
    }


def _payload(code="600001.SH", score=0.88):
    features = {spec.row_key: 1.0 for spec in SPECS}
    features[SPECS[0].row_key] = None
    return {
        "ts_code": code,
        "score": score,
        "feature_count": len(SPECS) - 1,
        "feature_missing": 1,
        "feature_ts_event_ns": 1767225600_000_000_000,
        "features": features,
        "model_id": "limit_up_v3",
        "model_version": "v1",
    }


# ── 纯函数 ────────────────────────────────────────────────────────────────


def test_features_from_row_covers_all_249_in_model_order():
    row = {spec.row_keys[0]: 1.5 for spec in SPECS}
    features, present = features_from_row(row)
    assert list(features) == [spec.row_key for spec in SPECS]
    assert len(features) == 249
    assert present == 249


def test_features_from_row_missing_row_is_all_none():
    features, present = features_from_row(None)
    assert len(features) == 249
    assert present == 0
    assert all(value is None for value in features.values())


# ── 落库：只 UPDATE、幂等 ─────────────────────────────────────────────────


def test_update_only_touches_existing_rows(tmp_path):
    db = _db(tmp_path)
    assert write_limit_up_log(db, _record()) is True
    assert write_limit_up_log(db, _record(event=EVENT_FIRST_BREAK, tick_time="10:15:00.000")) is True

    updated, missing = update_limit_up_log_close(db, DATE, [_payload()])
    assert (updated, missing) == (2, 0), "同票两行共用同一份收盘快照"

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            f"SELECT event_type, seal_prob, eval_mode, eval_at, feature_count, features_text "
            f"FROM {TABLE} WHERE trade_date = ? ORDER BY event_type",
            (DATE,),
        ).fetchall()
    finally:
        conn.close()
    assert [row[0] for row in rows] == [EVENT_FIRST_BREAK, EVENT_FIRST_TOUCH]
    for _, score, mode, eval_at, count, text in rows:
        assert score == 0.88
        assert mode == EVAL_MODE_CLOSE
        assert eval_at
        assert count == len(SPECS) - 1
        assert len(json.loads(text)) == len(SPECS)


def test_update_never_inserts(tmp_path):
    db = _db(tmp_path)
    updated, missing = update_limit_up_log_close(db, DATE, [_payload("999999.SZ")])
    assert (updated, missing) == (0, 1)
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0] == 0
    finally:
        conn.close()


def test_update_is_idempotent(tmp_path):
    db = _db(tmp_path)
    write_limit_up_log(db, _record())
    first = update_limit_up_log_close(db, DATE, [_payload(score=0.88)])
    second = update_limit_up_log_close(db, DATE, [_payload(score=0.88)])
    assert first == second == (1, 0)
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            f"SELECT seal_prob FROM {TABLE} WHERE trade_date = ?", (DATE,)
        ).fetchone()[0] == 0.88
    finally:
        conn.close()


def test_update_does_not_clear_event_metadata(tmp_path):
    """收盘填充只覆盖特征/分数，事件元数据（触板时间/价格）必须原样保留。"""
    db = _db(tmp_path)
    write_limit_up_log(db, _record())
    update_limit_up_log_close(db, DATE, [_payload()])
    conn = sqlite3.connect(db)
    try:
        row = conn.execute(
            f"SELECT tick_time, price, pct_chg FROM {TABLE} WHERE trade_date = ?", (DATE,)
        ).fetchone()
    finally:
        conn.close()
    assert row == ("09:31:00.000", 5.84, 9.98)


# ── 端到端（替身因子段 + 替身模型）──────────────────────────────────────


class _FakeSnapshot:
    def __init__(self, reading):
        self._reading = reading

    def read(self):
        return self._reading

    def close(self):
        pass


def _reading(code: str, value: float = 2.0, ts_event: int = 1767225600_000_000_000):
    """按 SPECS 造一份"每列都有值"的因子快照（信号 → payload.values）。"""
    by_signal: dict[str, dict[str, float]] = {}
    for spec in SPECS:
        by_signal.setdefault(spec.signal, {})[spec.name] = value
    values = {
        (signal, code): FactorValue(
            signal=signal,
            symbol=code,
            payload={"values": fields, "ts_event": ts_event},
            ver=1,
            slot=1,
        )
        for signal, fields in by_signal.items()
    }
    return FactorReading(
        values=values, signature=b"", stable=True, slot_count=1, slot_size=1
    )


def test_fill_from_snapshot_writes_close_values(tmp_path, monkeypatch):
    db = _db(tmp_path)
    write_limit_up_log(db, _record())
    # 同一票当天还有炸板行
    write_limit_up_log(db, _record(event=EVENT_FIRST_BREAK, tick_time="10:15:00.000"))

    reading = _reading("600001.SH")
    monkeypatch.setattr(
        "app.runner.factor_snapshot.FactorSnapshot",
        lambda seg: _FakeSnapshot(reading),
    )
    monkeypatch.setattr("app.models.pkl249.load_model", lambda path: object())
    monkeypatch.setattr(
        "app.audit.close_fill._scores", lambda model, rows, trade_date: {"600001.SH": 0.77}
    )

    stats = fill_limit_up_log_from_snapshot(
        db_path=db,
        trade_date=DATE,
        segment="/tmp/whatever",
        model_dir=tmp_path / "limit_up_v3" / "v1" / "model",
    )
    assert stats["codes"] == 1
    assert stats["filled"] == 1
    assert stats["no_row"] == 0
    assert stats["no_score"] == 0
    assert stats["updated"] == 2
    assert stats["missing"] == 0

    conn = sqlite3.connect(db)
    try:
        rows = conn.execute(
            f"SELECT seal_prob, feature_count, feature_missing, eval_mode FROM {TABLE} "
            f"WHERE trade_date = ?",
            (DATE,),
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 2
    for score, count, missing, mode in rows:
        assert score == 0.77
        assert count == 249
        assert missing == 0
        assert mode == EVAL_MODE_CLOSE


def test_fill_dry_run_does_not_write(tmp_path, monkeypatch):
    db = _db(tmp_path)
    write_limit_up_log(db, _record())
    reading = _reading("600001.SH", ts_event=1)
    monkeypatch.setattr(
        "app.runner.factor_snapshot.FactorSnapshot", lambda seg: _FakeSnapshot(reading)
    )
    monkeypatch.setattr("app.models.pkl249.load_model", lambda path: object())
    monkeypatch.setattr("app.audit.close_fill._scores", lambda *a, **kw: {})

    stats = fill_limit_up_log_from_snapshot(
        db_path=db,
        trade_date=DATE,
        segment="/tmp/whatever",
        model_dir=tmp_path / "limit_up_v3" / "v1" / "model",
        dry_run=True,
    )
    assert stats["filled"] == 1
    assert stats["updated"] == 0
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            f"SELECT seal_prob FROM {TABLE} WHERE trade_date = ?", (DATE,)
        ).fetchone()[0] is None
    finally:
        conn.close()
