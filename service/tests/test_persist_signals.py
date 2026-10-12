"""persist_signals 单元测试（mock 信号，验证落盘逻辑）。"""

import sqlite3

from app.persistence.persist_signals import persist_signals
from app.persistence.schema import init_immutable_db


def _kline_signal(symbol="600000.SH", close=11.0, open_=10.0, high=11.0, low=9.5, volume=300.0):
    return {
        "name": "kline_1min",
        "symbol": symbol,
        "ts": 34_260_000_000_000,  # 纳秒
        "values": [
            ["value", close],
            ["open", open_],
            ["high", high],
            ["low", low],
            ["volume", volume],
        ],
    }


def _seal_signal(symbol="600000.SH", event_code=1.0, first_seal_time=34_260_000_000_000, is_one_word=0.0):
    return {
        "name": "seal",
        "symbol": symbol,
        "ts": 34_260_000_000_000,
        "values": [
            ["value", event_code],
            ["pct_chg", 10.0],
            ["seal_amount", 110.0],
            ["pending_vol_spread", 500.0],
            ["first_touch_time", 34_200_000_000_000],
            ["first_seal_time", first_seal_time],
            ["zhaban_count", 0.0],
            ["is_one_word", is_one_word],
        ],
    }


def test_persist_seal_stock_status(tmp_path):
    """封板事件同时落 seal_event + stock_status（最新状态 UPSERT）。"""
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)

    stats = persist_signals([_seal_signal()], "20260914", db)
    assert stats == {"kline": 0, "seal": 1}

    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT seal_state, seal_amount, pct_chg, is_one_word, first_seal_time "
        "FROM stock_status WHERE trade_date='20260914' AND ts_code='600000.SH'"
    ).fetchone()
    conn.close()
    assert row[0] == "首封"
    assert row[1] == 110.0  # seal_amount
    assert row[2] == 10.0   # pct_chg
    assert row[3] == 0      # is_one_word
    assert row[4] == "09:31:00"  # first_seal_time


def test_persist_kline(tmp_path):
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)

    stats = persist_signals([_kline_signal()], "20260914", db)
    assert stats == {"kline": 1, "seal": 0}

    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT ts_code, close, open, high, low, volume FROM kline_bar WHERE trade_date='20260914'"
    ).fetchone()
    conn.close()
    assert row[0] == "600000.SH"
    assert row[1] == 11.0  # close
    assert row[2] == 10.0  # open
    assert row[4] == 9.5   # low


def test_persist_seal(tmp_path):
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)

    stats = persist_signals([_seal_signal()], "20260914", db)
    assert stats == {"kline": 0, "seal": 1}

    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT event_type, is_one_word FROM seal_event WHERE trade_date='20260914'"
    ).fetchone()
    conn.close()
    assert row[0] == "first_seal"
    assert row[1] == 0


def test_persist_mixed(tmp_path):
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)

    stats = persist_signals([_kline_signal(), _seal_signal()], "20260914", db)
    assert stats == {"kline": 1, "seal": 1}


def test_persist_kline_disabled_skips_only_kline(tmp_path):
    """persist_kline=False（回放）：不写 kline_bar，但 seal_event/stock_status 照写。"""
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)

    stats = persist_signals(
        [_kline_signal(), _seal_signal()], "20260914", db, persist_kline=False
    )
    assert stats == {"kline": 0, "seal": 1}

    conn = sqlite3.connect(db)
    kline_rows = conn.execute(
        "SELECT COUNT(*) FROM kline_bar WHERE trade_date='20260914'"
    ).fetchone()[0]
    seal_rows = conn.execute(
        "SELECT COUNT(*) FROM seal_event WHERE trade_date='20260914'"
    ).fetchone()[0]
    status_rows = conn.execute(
        "SELECT COUNT(*) FROM stock_status WHERE trade_date='20260914'"
    ).fetchone()[0]
    conn.close()
    assert kline_rows == 0  # 回放跳过
    assert seal_rows == 1
    assert status_rows == 1


def test_missing_fields_are_written_as_null(tmp_path):
    """信号未携带的字段写 NULL，不得用 0.0 兜底（0 与 null 语义，契约 §3.1）。"""
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)

    signal = {"name": "seal", "symbol": "600000.SH", "ts": 34_260_000_000_000, "values": [["value", 1.0]]}
    persist_signals([signal], "20260914", db)

    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT price, pct_chg, upper_limit, pre_close, seal_amount, pending_vol_spread, first_seal_time "
        "FROM stock_status WHERE trade_date='20260914' AND ts_code='600000.SH'"
    ).fetchone()
    conn.close()
    assert all(value is None for value in row[:6]), "缺失字段必须是 NULL，不能是 0.0"
    assert row[6] == ""  # 没有首封时间戳 → 空串（看板时间列 → null）


def test_zero_values_are_kept_as_zero(tmp_path):
    """0 是合法值：平盘涨幅 / 零成交额必须原样落库，不能被当成缺失。"""
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)

    signal = {
        "name": "seal",
        "symbol": "600000.SH",
        "ts": 34_260_000_000_000,
        "values": [["value", 3.0], ["pct_chg", 0.0], ["seal_amount", 0.0]],
    }
    persist_signals([signal], "20260914", db)

    conn = sqlite3.connect(db)
    row = conn.execute(
        "SELECT pct_chg, seal_amount FROM stock_status "
        "WHERE trade_date='20260914' AND ts_code='600000.SH'"
    ).fetchone()
    conn.close()
    assert row == (0.0, 0.0)


def test_kline_missing_values_are_null(tmp_path):
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)

    signal = {"name": "kline_1min", "symbol": "600000.SH", "ts": 34_260_000_000_000, "values": [["value", 11.0]]}
    persist_signals([signal], "20260914", db)

    conn = sqlite3.connect(db)
    row = conn.execute("SELECT open, high, low, volume FROM kline_bar WHERE trade_date='20260914'").fetchone()
    conn.close()
    assert row == (None, None, None, None)
