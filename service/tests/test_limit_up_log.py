"""首次涨停日志表：每票每天只留第一条，249 参数存一个大 JSON 文本。"""

import json
import sqlite3

from app.persistence.limit_up_log import reset_limit_up_log, write_limit_up_log
from app.persistence.schema import init_immutable_db

DATE = "20261204"


def _record(score: float) -> dict:
    features = {f"f{index:03d}": float(index) for index in range(249)}
    return {
        "event": "limit_up_score",
        "trade_date": DATE,
        "ts_code": "600001.SH",
        "name": "测试股",
        "tick_time": "09:31:00.123",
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


def test_first_touch_only_and_big_text(tmp_path):
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)

    assert write_limit_up_log(path, _record(0.9)) is True
    # 同一票同一天第二次触板：保留第一条（INSERT OR IGNORE）
    assert write_limit_up_log(path, _record(0.1)) is False

    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT tick_time, tick_ns, seal_prob, feature_count, features_text "
        "FROM limit_up_first_log WHERE trade_date = ?",
        (DATE,),
    ).fetchall()
    conn.close()

    assert len(rows) == 1
    tick_time, tick_ns, seal_prob, feature_count, features_text = rows[0]
    assert tick_time == "09:31:00.123"
    assert tick_ns == (9 * 3600 + 31 * 60) * 1_000_000_000 + 123_000_000
    assert seal_prob == 0.9
    assert feature_count == 249
    features = json.loads(features_text)
    assert len(features) == 249
    assert list(features)[0] == "f000"
    assert list(features)[-1] == "f248"
    assert features["f100"] == 100.0


def test_reset_by_trade_date(tmp_path):
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    assert write_limit_up_log(path, _record(0.9)) is True
    assert reset_limit_up_log(DATE, path) == 1
    conn = sqlite3.connect(path)
    count = conn.execute(
        "SELECT COUNT(*) FROM limit_up_first_log WHERE trade_date = ?", (DATE,)
    ).fetchone()[0]
    conn.close()
    assert count == 0
