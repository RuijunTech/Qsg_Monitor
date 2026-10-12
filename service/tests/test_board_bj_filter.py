"""board 页剔除北交所（.BJ）的过滤测试。

覆盖三处判据：
- `is_bj` 后缀判定；
- `_snapshot_common.read_snapshots()` 读 shm 全市场快照时剔除（5 张快照表共用入口）；
- `_snapshot_common._build_rows()` 读侧兜底（清掉改动前已落表的 BJ 行）；
- 翘板模式04 逐 tick 入池前跳过。
"""

import sqlite3

from app.board import _snapshot_common, first_board_auction, tipping_mode
from app.persistence.schema import init_immutable_db


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def test_is_bj():
    assert _snapshot_common.is_bj("830001.BJ")
    assert _snapshot_common.is_bj("430047.BJ")
    assert not _snapshot_common.is_bj("600000.SH")
    assert not _snapshot_common.is_bj("000001.SZ")


def test_read_snapshots_excludes_bj(monkeypatch):
    class FakeReader:
        def open(self):
            return True

        def read_snapshots(self):
            return {"600000.SH": {"price": 1.0}, "830001.BJ": {"price": 1.0}}

        def close(self):
            pass

    monkeypatch.setattr(_snapshot_common, "MarketSnapshotReader", lambda *a, **k: FakeReader())
    out = _snapshot_common.read_snapshots()
    assert set(out) == {"600000.SH"}


def test_build_rows_excludes_bj(monkeypatch, tmp_path):
    """读侧兜底：库里即使有 BJ 行，也不进 board 行。"""
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO first_board_auction_snapshot "
        "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [
            ("20260915", "600000.SH", "09:25:00", 10.0, 1.0e7, 11.0, 10.0, 1.0e7),
            ("20260915", "830001.BJ", "09:25:00", 10.0, 1.0e7, 11.0, 10.0, 1.0e7),
        ],
    )
    conn.commit()
    conn.close()
    rows = first_board_auction.build_rows("20260915")
    assert [r["row_id"] for r in rows] == ["600000.SH"]


def test_tipping_skips_bj_tick(monkeypatch, tmp_path):
    """翘板模式04：北交所 tick 不入池。"""
    path = _db(monkeypatch, tmp_path)
    tipping_mode._active.clear()
    tipping_mode._active_date = ""
    tick = type("T", (), {"code": "830001", "time": "10:00:00.000", "price": 9.2,
                          "pre_close": 10.0, "low": 9.0, "lower_limit": 9.0,
                          "acc_turover": 1.2e8, "upper_limit": 11.0})()
    tipping_mode.update_tick("20260915", tick)
    conn = sqlite3.connect(path)
    count = conn.execute("SELECT COUNT(*) FROM tipping_mode_snapshot").fetchone()[0]
    conn.close()
    assert count == 0
