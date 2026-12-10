"""首次事件日志表：每票每天每类（触板/炸板）只留第一条，249 参数存一个大 JSON 文本。"""

import json
import sqlite3

from app.persistence.limit_up_log import (
    EVENT_FIRST_BREAK,
    EVENT_FIRST_TOUCH,
    reset_limit_up_log,
    write_limit_up_log,
)
from app.persistence.schema import init_immutable_db

DATE = "20261204"

_OLD_DDL = """
CREATE TABLE limit_up_first_log (
    trade_date TEXT NOT NULL,
    ts_code TEXT NOT NULL,
    name TEXT,
    tick_time TEXT,
    tick_ns INTEGER,
    price REAL,
    upper_limit REAL,
    pre_close REAL,
    pct_chg REAL,
    model_id TEXT,
    model_version TEXT,
    seal_prob REAL,
    feature_ts_event_ns INTEGER,
    feature_count INTEGER,
    feature_missing INTEGER,
    features_text TEXT,
    created_at TEXT,
    PRIMARY KEY(trade_date, ts_code)
)
"""


def _record(
    score: float,
    event_type: str = EVENT_FIRST_TOUCH,
    ts_code: str = "600001.SH",
    tick_time: str = "09:31:00.123",
) -> dict:
    features = {f"f{index:03d}": float(index) for index in range(249)}
    return {
        "event": "limit_up_break" if event_type == EVENT_FIRST_BREAK else "limit_up_score",
        "event_type": event_type,
        "trade_date": DATE,
        "ts_code": ts_code,
        "name": "测试股",
        "tick_time": tick_time,
        "price": 11.0,
        "upper_limit": 11.0,
        "pre_close": 10.0,
        "pct_chg": 10.0,
        "model_id": "limit_up_v3",
        "model_version": "v1",
        "score": score,
        "feature_ts_event_ns": 123,
        "feature_count": 249,
        "feature_missing": 0,
        "features": features,
        "logged_at": "2026-12-04T09:31:00+08:00",
    }


def _rows(path: str) -> list[tuple]:
    conn = sqlite3.connect(path)
    try:
        return conn.execute(
            "SELECT event_type, tick_time, seal_prob, feature_count, features_text "
            "FROM limit_up_first_log WHERE trade_date = ? ORDER BY event_type",
            (DATE,),
        ).fetchall()
    finally:
        conn.close()


def test_each_event_type_keeps_first_row(tmp_path):
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)

    assert write_limit_up_log(path, _record(0.9)) is True
    # 同一票同类型第二次：保留第一条（INSERT OR IGNORE）
    assert write_limit_up_log(path, _record(0.1)) is False
    # 不同类型各留一行
    assert write_limit_up_log(
        path, _record(0.2, EVENT_FIRST_BREAK, tick_time="10:15:00.000")
    ) is True
    assert write_limit_up_log(
        path, _record(0.05, EVENT_FIRST_BREAK, tick_time="10:16:00.000")
    ) is False

    rows = _rows(path)
    assert [row[0] for row in rows] == [EVENT_FIRST_BREAK, EVENT_FIRST_TOUCH]
    break_time, touch_time = rows[0][1], rows[1][1]
    assert break_time == "10:15:00.000"
    assert touch_time == "09:31:00.123"
    assert rows[0][2] == 0.2
    assert rows[1][2] == 0.9


def test_big_text_and_tick_ns(tmp_path):
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    assert write_limit_up_log(path, _record(0.9)) is True

    conn = sqlite3.connect(path)
    try:
        tick_ns, feature_count, features_text = conn.execute(
            "SELECT tick_ns, feature_count, features_text FROM limit_up_first_log "
            "WHERE trade_date = ? AND event_type = ?",
            (DATE, EVENT_FIRST_TOUCH),
        ).fetchone()
    finally:
        conn.close()

    assert tick_ns == (9 * 3600 + 31 * 60) * 1_000_000_000 + 123_000_000
    assert feature_count == 249
    features = json.loads(features_text)
    assert len(features) == 249
    assert list(features)[0] == "f000"
    assert list(features)[-1] == "f248"
    assert features["f100"] == 100.0


def test_invalid_event_type_rejected(tmp_path):
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)

    assert write_limit_up_log(path, _record(0.9, "first_seal")) is False
    assert _rows(path) == []


def test_reset_by_trade_date_clears_all_types(tmp_path):
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    assert write_limit_up_log(path, _record(0.9)) is True
    assert write_limit_up_log(
        path, _record(0.2, EVENT_FIRST_BREAK, tick_time="10:15:00.000")
    ) is True
    assert reset_limit_up_log(DATE, path) == 2
    assert _rows(path) == []


def test_migrates_old_single_row_table(tmp_path):
    """旧库（PK 只有 trade_date+ts_code）→ 事件表；旧行标 first_touch，且幂等。"""
    path = str(tmp_path / "immutable.db")
    conn = sqlite3.connect(path)
    conn.execute(_OLD_DDL)
    conn.execute(
        "INSERT INTO limit_up_first_log "
        "(trade_date, ts_code, tick_time, seal_prob, feature_count) VALUES (?,?,?,?,?)",
        (DATE, "600001.SH", "09:31:00.123", 0.9, 249),
    )
    conn.commit()
    conn.close()

    init_immutable_db(path)

    conn = sqlite3.connect(path)
    try:
        pk = [row[1] for row in conn.execute("PRAGMA table_info(limit_up_first_log)") if row[5]]
        migrated = conn.execute(
            "SELECT event_type, seal_prob FROM limit_up_first_log WHERE trade_date = ?",
            (DATE,),
        ).fetchall()
    finally:
        conn.close()

    assert pk == ["trade_date", "ts_code", "event_type"]
    assert migrated == [(EVENT_FIRST_TOUCH, 0.9)]

    # 迁移后可以给同一票写炸板行
    assert write_limit_up_log(
        path, _record(0.2, EVENT_FIRST_BREAK, tick_time="10:15:00.000")
    ) is True

    # 再初始化一次：不重复迁移、不丢行
    init_immutable_db(path)
    assert len(_rows(path)) == 2
