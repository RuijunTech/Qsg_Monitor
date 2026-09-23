"""#11 最新价与 `/market` 对齐（仅首板组两张表 first_board_auction / first_board_intraday）。

口径：竞价窗口（09:15–09:30、14:57–15:00）内用 `bid_p1`（无则 `price`），其余用 `price`（无则 `bid_p1`）；
≤0 → null。连板组/翘板/容量不做此对齐。
"""

import sqlite3

from app.board import consecutive_auction, first_board_auction, first_board_intraday
from app.board._snapshot_common import market_aligned_price
from app.persistence.schema import init_immutable_db


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _ns(hour: int, minute: int, second: int = 0) -> int:
    return (hour * 3600 + minute * 60 + second) * 1_000_000_000


def _snap(ns: int, price: float, pre_close: float, amount: float, bid_p1: float, upper_limit: float) -> dict:
    return {
        "tick_time_ns": ns,
        "price": price,
        "pre_close": pre_close,
        "amount": amount,
        "bid_p1": bid_p1,
        "upper_limit": upper_limit,
    }


def _seed_daily_limit(path: str, trade_date: str, limit_times: dict[str, int]) -> None:
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) VALUES (?,?,?,?,?,?)",
        [(trade_date, ts, "U", times, 10.0, ts) for ts, times in limit_times.items()],
    )
    conn.commit()
    conn.close()


def test_market_aligned_price_rules():
    assert market_aligned_price({"price": 0.0, "bid_p1": 5.9}, _ns(9, 20)) == 5.9  # 竞价窗口 → bid_p1
    assert market_aligned_price({"price": 6.05, "bid_p1": 6.04}, _ns(10, 0)) == 6.05  # 盘中 → last_price
    assert market_aligned_price({"price": 11.0, "bid_p1": 10.85}, _ns(14, 58)) == 10.85  # 收盘竞价 → bid_p1
    assert market_aligned_price({"price": 0.0, "bid_p1": 0.0}, _ns(10, 0)) is None  # ≤0 → null


def test_first_board_auction_price_uses_bid_p1_in_auction_window(monkeypatch, tmp_path):
    """09:15–09:30 内 `last_price=0` → 对齐后取 `bid_p1`（不再显示 0）。"""
    _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915", {"600488.SH": _snap(_ns(9, 20), 0.0, 5.36, 0.0, 5.9, 5.9)}
    )
    assert first_board_auction.build_rows("20260915")[0]["price"] == 5.9


def test_first_board_auction_price_uses_last_price_outside_auction(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915", {"600488.SH": _snap(_ns(9, 25), 5.9, 5.36, 0.0, 5.9, 5.9)}
    )
    first_board_auction.update_snapshot(
        "20260915", {"600488.SH": _snap(_ns(10, 0), 6.05, 5.36, 1.0, 6.04, 5.9)}
    )
    assert first_board_auction.build_rows("20260915")[0]["price"] == 6.05


def test_first_board_intraday_price_aligns_in_closing_auction(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    first_board_intraday.update_snapshot(
        "20260915", {"600001.SH": _snap(_ns(14, 58), 11.0, 10.0, 1.0e8, 10.85, 11.0)}
    )
    assert first_board_intraday.build_rows("20260915")[0]["price"] == 10.85


def test_consecutive_auction_price_not_aligned(monkeypatch, tmp_path):
    """连板竞价不做对齐：竞价窗口内 #11 仍是原始 `last_price`。"""
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {"600001.SH": 1})
    consecutive_auction.update_snapshot(
        "20260915", {"600001.SH": _snap(_ns(9, 20), 0.0, 10.0, 0.0, 11.0, 11.0)}
    )
    assert consecutive_auction.build_rows("20260915")[0]["price"] == 0.0
