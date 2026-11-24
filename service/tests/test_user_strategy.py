"""用户策略表（固定来源）：实时列刷新只更新已入名单的行，不新增/不删除。"""

import sqlite3

from app.board import user_strategy
from app.persistence.schema import init_immutable_db

TRADE_DATE = "20261022"


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _seed(path: str, rows: list[tuple]) -> None:
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO user_strategy_snapshot (trade_date, ts_code, time) VALUES (?,?,?)", rows
    )
    conn.commit()
    conn.close()


def _read(path: str) -> dict[str, dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    out = {
        str(r["ts_code"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM user_strategy_snapshot WHERE trade_date = ?", (TRADE_DATE,)
        )
    }
    conn.close()
    return out


def _ns(hour: int, minute: int) -> int:
    return (hour * 3600 + minute * 60) * 1_000_000_000


def _snap(ns: int, price: float, pre_close: float, amount: float) -> dict:
    return {"tick_time_ns": ns, "price": price, "pre_close": pre_close, "amount": amount}


def test_updates_only_listed_rows_and_freezes_time(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed(path, [(TRADE_DATE, "300708.SZ", "09:54:27")])

    written = user_strategy.update_snapshot(
        TRADE_DATE,
        {
            "300708.SZ": _snap(_ns(10, 5), 12.34, 11.0, 5.6e8),
            "600001.SH": _snap(_ns(10, 5), 99.0, 90.0, 1e9),  # 不在名单：不得入表
        },
    )

    assert written == 1
    rows = _read(path)
    assert set(rows) == {"300708.SZ"}  # 名单外不新增
    row = rows["300708.SZ"]
    assert row["time"] == "09:54:27"  # time 冻结在入名单时刻
    assert row["price"] == 12.34
    assert row["pct_chg"] == 12.18  # (12.34-11)/11，写入侧保留 2 位
    assert row["amount"] == 5.6e8


def test_skips_pre_open_ticks_and_invalid_price(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed(path, [(TRADE_DATE, "300708.SZ", "09:20:00"), (TRADE_DATE, "600002.SH", "09:31:00")])

    # <09:30 的竞价价不写（竞价两列由 auction_limit 提供）；price<=0 不覆盖。
    user_strategy.update_snapshot(
        TRADE_DATE,
        {
            "300708.SZ": _snap(_ns(9, 25), 13.0, 11.0, 1e8),
            "600002.SH": _snap(_ns(9, 31), 0.0, 11.0, 1e8),
        },
    )

    rows = _read(path)
    assert rows["300708.SZ"]["price"] is None
    assert rows["600002.SH"]["price"] is None


def test_no_listed_rows_is_noop(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    assert user_strategy.update_snapshot(TRADE_DATE, {"600001.SH": _snap(_ns(10, 0), 10.0, 9.0, 1e8)}) == 0
    assert _read(path) == {}
