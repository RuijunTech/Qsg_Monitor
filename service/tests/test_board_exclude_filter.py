"""board 页剔除「北交所(.BJ) + ST」的过滤测试。

覆盖：
- `is_bj` 后缀判定 / `set_st_codes` + `is_excluded`；
- `_snapshot_common.read_snapshots()` 读 shm 全市场快照时剔除 BJ（ST 需 trade_date，见写入侧）；
- 写入侧 `update_snapshot`（竞价/盘中）剔除 BJ+ST；
- 读侧 `_build_rows()` 兜底剔除；
- 翘板模式04 逐 tick 跳过；
- `TushareClient.stock_st` 调用参数/解析。
"""

import sqlite3

from app.board import _snapshot_common, first_board_auction, tipping_mode
from app.persistence.schema import init_immutable_db


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _ns(hour: int, minute: int, second: int = 0) -> int:
    return (hour * 3600 + minute * 60 + second) * 1_000_000_000


def _snap(ns: int, price: float = 5.9, pre_close: float = 5.36, upper: float = 5.9) -> dict:
    return {"tick_time_ns": ns, "price": price, "pre_close": pre_close, "amount": 1.0e7,
            "bid_p1": price, "upper_limit": upper, "bid_v1": 1000}


def _clear_st():
    _snapshot_common.set_st_codes("", [])


def _seed_seal_prob(path: str, trade_date: str, codes: list[str], prob: float = 0.9) -> None:
    """看板展示门槛（>=75%）测试前置：给指定标的写入封板概率。"""
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO strategy_score "
        "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at, release_id) "
        "VALUES (?,?,?,?,?,?,'test-release')",
        [(trade_date, code, "limit_up_v1", 50.0, prob, "2026-09-15T10:00:00+08:00") for code in codes],
    )
    conn.commit()
    conn.close()


def test_is_bj():
    assert _snapshot_common.is_bj("830001.BJ")
    assert _snapshot_common.is_bj("430047.BJ")
    assert not _snapshot_common.is_bj("600000.SH")
    assert not _snapshot_common.is_bj("000001.SZ")


def test_is_excluded_bj_and_st():
    _clear_st()
    _snapshot_common.set_st_codes("20260915", ["600000.SH"])
    assert _snapshot_common.is_excluded("830001.BJ", "20260915")  # BJ
    assert _snapshot_common.is_excluded("600000.SH", "20260915")  # ST
    assert not _snapshot_common.is_excluded("000001.SZ", "20260915")
    # trade_date 不匹配（如回放历史日）→ ST 名单不生效
    assert not _snapshot_common.is_excluded("600000.SH", "20260916")
    assert _snapshot_common.st_codes("20260916") == frozenset()
    _clear_st()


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


def test_write_auction_excludes_st(monkeypatch, tmp_path):
    """写入侧（竞价表）按 trade_date 的 ST 名单剔除。"""
    path = _db(monkeypatch, tmp_path)
    _snapshot_common.set_st_codes("20260915", ["600488.SH"])
    first_board_auction.update_snapshot(
        "20260915", {"600488.SH": _snap(_ns(9, 25)), "600000.SH": _snap(_ns(9, 25))}
    )
    conn = sqlite3.connect(path)
    codes = {r[0] for r in conn.execute("SELECT ts_code FROM first_board_auction_snapshot")}
    conn.close()
    assert codes == {"600000.SH"}
    _clear_st()


def test_build_rows_excludes_bj_and_st(monkeypatch, tmp_path):
    """读侧兜底：库里即使有 BJ/ST 行，也不进 board 行。"""
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO first_board_auction_snapshot "
        "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [
            ("20260915", "600000.SH", "09:25:00", 10.0, 1.0e7, 11.0, 10.0, 1.0e7),
            ("20260915", "830001.BJ", "09:25:00", 10.0, 1.0e7, 11.0, 10.0, 1.0e7),
            ("20260915", "600488.SH", "09:25:00", 10.0, 1.0e7, 11.0, 10.0, 1.0e7),
        ],
    )
    conn.commit()
    conn.close()
    _snapshot_common.set_st_codes("20260915", ["600488.SH"])
    _seed_seal_prob(path, "20260915", ["600000.SH"])
    rows = first_board_auction.build_rows("20260915")
    assert [r["row_id"] for r in rows] == ["600000.SH"]
    _clear_st()


def test_tipping_skips_bj_and_st_tick(monkeypatch, tmp_path):
    """翘板模式04：北交所 / ST tick 不入池。"""
    path = _db(monkeypatch, tmp_path)
    tipping_mode._active.clear()
    tipping_mode._active_date = ""
    _snapshot_common.set_st_codes("20260915", ["600002.SH"])
    base = {"time": "10:00:00.000", "price": 9.2, "pre_close": 10.0, "low": 9.0,
            "lower_limit": 9.0, "acc_turover": 1.2e8, "upper_limit": 11.0}
    tipping_mode.update_tick("20260915", type("T", (), {"code": "830001", **base})())  # BJ
    tipping_mode.update_tick("20260915", type("T", (), {"code": "600002", **base})())  # ST
    conn = sqlite3.connect(path)
    count = conn.execute("SELECT COUNT(*) FROM tipping_mode_snapshot").fetchone()[0]
    conn.close()
    assert count == 0
    _clear_st()


def test_tushare_client_stock_st(monkeypatch):
    from app.sector.tushare_client import TushareClient

    client = TushareClient("token")
    captured = {}

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "code": 0,
                "data": {"fields": ["ts_code", "name", "type"], "items": [["600000.SH", "ST某某", "ST"]]},
            }

    def fake_post(url, json):
        captured["url"] = url
        captured["body"] = json
        return FakeResp()

    monkeypatch.setattr(client._http, "post", fake_post)
    rows = client.stock_st("20260915")
    assert rows == [{"ts_code": "600000.SH", "name": "ST某某", "type": "ST"}]
    assert captured["body"]["api_name"] == "stock_st"
    assert captured["body"]["params"] == {"trade_date": "20260915"}
    assert "ts_code" in captured["body"]["fields"]
