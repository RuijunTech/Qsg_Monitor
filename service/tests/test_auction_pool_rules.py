"""首板/连板竞价新入池规则（2026-11-24）。

规则：
- 09:20 起才计算入池；
- 相对涨幅 >= 涨停幅度 × 0.7（10% 板→7%，20% 板→14%）；
- 昨日池判据（首板 == 0 / 连板 == 1）；
- 入池不看封板概率（分数只影响展示层）。

测试只打行情/池条件，不依赖 model_score_latest。
"""

import sqlite3

from app.board import consecutive_auction, first_board_auction
from app.persistence.schema import init_immutable_db


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _ns(hour: int, minute: int, second: int = 0) -> int:
    return (hour * 3600 + minute * 60 + second) * 1_000_000_000


def _snap(ns: int, *, pre_close: float, bid_p1: float, upper_limit: float,
          price: float = 0.0, amount: float = 0.0) -> dict:
    return {
        "tick_time_ns": ns,
        "price": price,
        "pre_close": pre_close,
        "amount": amount,
        "bid_p1": bid_p1,
        "upper_limit": upper_limit,
    }


def _rows(path: str) -> dict[str, dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = {str(r["ts_code"]): dict(r) for r in conn.execute(
        "SELECT * FROM first_board_auction_snapshot WHERE trade_date='20260915'"
    )}
    conn.close()
    return rows


def test_no_entry_before_0920(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(9, 19, 59), pre_close=10.0, bid_p1=11.0, upper_limit=11.0)},
    )
    assert _rows(path) == {}


def test_entry_at_0920_not_required_to_touch_limit(monkeypatch, tmp_path):
    """新规则替换「有效价 >= 涨停价」：+7.5% 但未顶板也入池。"""
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(9, 20), pre_close=10.0, bid_p1=10.75, upper_limit=11.0)},
    )
    rows = _rows(path)
    assert set(rows) == {"600001.SH"}
    assert rows["600001.SH"]["time"] == "09:20:00"
    assert rows["600001.SH"]["auction_pct"] == 7.5


def test_relative_gain_scales_with_limit_percent(monkeypatch, tmp_path):
    """10% 板要 7%，20% 板要 14%；以涨停幅度为基准，不是固定 7%。"""
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {
            # 10% 板：6.9% 不入，7.0% 入
            "600001.SH": _snap(_ns(9, 20), pre_close=10.0, bid_p1=10.69, upper_limit=11.0),
            "600002.SH": _snap(_ns(9, 20), pre_close=10.0, bid_p1=10.70, upper_limit=11.0),
            # 20% 板：13.9% 不入，14.0% 入
            "600003.SH": _snap(_ns(9, 20), pre_close=10.0, bid_p1=11.39, upper_limit=12.0),
            "600004.SH": _snap(_ns(9, 20), pre_close=10.0, bid_p1=11.40, upper_limit=12.0),
        },
    )
    assert set(_rows(path)) == {"600002.SH", "600004.SH"}


def test_known_row_kept_when_gain_drops(monkeypatch, tmp_path):
    """只增不删：入池后涨幅回落，只更新实时列。"""
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(9, 20), pre_close=10.0, bid_p1=10.8, upper_limit=11.0)},
    )
    first_board_auction.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(9, 24), pre_close=10.0, bid_p1=10.2, upper_limit=11.0)},
    )
    rows = _rows(path)
    assert set(rows) == {"600001.SH"}
    assert rows["600001.SH"]["time"] == "09:20:00"
    assert rows["600001.SH"]["price"] == 10.2


def test_invalid_limit_prices_do_not_enter(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(9, 20), pre_close=10.0, bid_p1=10.8, upper_limit=10.0)},
    )
    assert _rows(path) == {}


def test_consecutive_auction_uses_same_new_rule(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) "
        "VALUES ('20260915','600001.SH','U',1,10.0,'测试')"
    )
    conn.commit()
    conn.close()
    consecutive_auction.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(9, 20), pre_close=10.0, bid_p1=10.8, upper_limit=11.0)},
    )
    conn = sqlite3.connect(path)
    rows = conn.execute(
        "SELECT ts_code, time FROM consecutive_auction_snapshot WHERE trade_date='20260915'"
    ).fetchall()
    conn.close()
    assert rows == [("600001.SH", "09:20:00")]
