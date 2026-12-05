"""容量模式02：流通市值≥50亿 ∧ 昨日成交额≥5亿 ∧ 今日涨幅≥7%（实时视图，不要求有板）。"""

import sqlite3

from app.board import broadcast, capacity_mode, columns, sources
from app.persistence.schema import init_immutable_db


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _ns(hour: int, minute: int, second: int = 0) -> int:
    return (hour * 3600 + minute * 60 + second) * 1_000_000_000


def _snap(ns: int, price: float, pre_close: float = 10.0, amount: float = 0.0) -> dict:
    return {"tick_time_ns": ns, "price": price, "pre_close": pre_close, "amount": amount,
            "bid_p1": price, "upper_limit": price, "lower_limit": pre_close * 0.9}


def _read(path: str, trade_date: str) -> dict[str, dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = {
        str(r["ts_code"]): dict(r)
        for r in conn.execute(
            "SELECT * FROM capacity_mode_snapshot WHERE trade_date = ?", (trade_date,)
        )
    }
    conn.close()
    return rows


def _mock_hist(monkeypatch, float_mv: dict, prev_amount: dict) -> None:
    monkeypatch.setattr(sources, "load_float_mv", lambda: float_mv)
    monkeypatch.setattr(sources, "load_prev_amount", lambda: prev_amount)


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


def test_schema_creates_capacity_mode_snapshot(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(capacity_mode_snapshot)")}
    conn.close()
    assert {"trade_date", "ts_code", "time", "pct_chg", "amount", "price", "auction_pct", "auction_amount"} <= cols


def test_writer_requires_all_three_conditions(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _mock_hist(monkeypatch, {"600001.SH": 6e9, "600002.SH": 6e9, "600003.SH": 1e9}, {"600001.SH": 6e8, "600003.SH": 6e8})
    # 10.7/10 = +7.0%
    capacity_mode.update_snapshot(
        "20260915",
        {
            "600001.SH": _snap(_ns(10, 0), price=10.7),  # 三条件全满足
            "600002.SH": _snap(_ns(10, 0), price=10.7),  # 缺昨日成交额
            "600003.SH": _snap(_ns(10, 0), price=10.7),  # 流通市值不足
            "600004.SH": _snap(_ns(10, 0), price=10.2),  # 涨幅不足（+2%）
        },
    )
    assert set(_read(path, "20260915")) == {"600001.SH"}
    assert _read(path, "20260915")["600001.SH"]["pct_chg"] == 7.0


def test_writer_prev_amount_threshold_uses_yuan(monkeypatch, tmp_path):
    """昨日成交额门槛按**元**判：5.0 亿元入池、4.99 亿元不进（Tushare amount 千元 ×1e3）。

    回归：早期把 ``daily.amount`` 当万元（×1e4）→ 门槛实际只剩 5000 万。
    """
    from app.sector import state as sector_state
    from app.sector.hist_cache import StockHist

    path = _db(monkeypatch, tmp_path)

    def _hist(ts: str, prev_amount_qian: float) -> StockHist:
        return StockHist(
            ts_code=ts, float_mv=600000.0, pct_chg=[0.0], amount=[0.0],
            turnover_rate_f=[0.0], prev_amount=prev_amount_qian,
        )

    class _Engine:
        hist_cache = type("_HC", (), {"data": {
            "600001.SH": _hist("600001.SH", 500000.0),  # 5.0 亿元
            "600002.SH": _hist("600002.SH", 499000.0),  # 4.99 亿元
        }})()

    monkeypatch.setattr(sector_state, "sector_engine", _Engine(), raising=False)
    monkeypatch.setattr(sources, "load_float_mv", lambda: {"600001.SH": 6e9, "600002.SH": 6e9})
    sources.invalidate_board_reads()
    capacity_mode.update_snapshot(
        "20260915",
        {
            "600001.SH": _snap(_ns(10, 0), price=10.7),
            "600002.SH": _snap(_ns(10, 0), price=10.7),
        },
    )
    assert set(_read(path, "20260915")) == {"600001.SH"}


def test_writer_keeps_when_drops_below_pct(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _mock_hist(monkeypatch, {"600001.SH": 6e9}, {"600001.SH": 6e8})
    capacity_mode.update_snapshot("20260915", {"600001.SH": _snap(_ns(10, 0), price=10.7)})
    assert set(_read(path, "20260915")) == {"600001.SH"}
    capacity_mode.update_snapshot("20260915", {"600001.SH": _snap(_ns(10, 5), price=10.2)})
    rows = _read(path, "20260915")
    assert set(rows) == {"600001.SH"}
    assert rows["600001.SH"]["time"] == "10:00:00"  # 冻结在首次入池
    assert rows["600001.SH"]["price"] == 10.2
    assert rows["600001.SH"]["pct_chg"] == 2.0


def test_writer_ignores_pre_auction_slot(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _mock_hist(monkeypatch, {"600001.SH": 6e9}, {"600001.SH": 6e8})
    capacity_mode.update_snapshot("20260915", {"600001.SH": _snap(0, price=0.0)})
    assert _read(path, "20260915") == {}


def test_build_panels_merges_capacity_mode(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _mock_hist(monkeypatch, {"600001.SH": 6e9}, {"600001.SH": 6e8})
    monkeypatch.setattr(sources, "panels_trade_date", lambda: "20260915")
    capacity_mode.update_snapshot("20260915", {"600001.SH": _snap(_ns(10, 0), price=10.7)})
    _seed_seal_prob(path, "20260915", ["600001.SH"])

    payload = broadcast.build_panels()
    # 不按组下标切片：GROUP_LAYOUT 可能新增分区（如用户策略组），按 id 取表更稳。
    tables = {t["id"]: t for group in payload["groups"] for t in group["tables"]}
    assert tables["capacity_mode"]["count"] == 1
    row = tables["capacity_mode"]["rows"][0]
    assert set(columns.FIELDS) <= set(row)
    assert row["pct_chg"] == 7.0
