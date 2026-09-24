"""首板竞价01 新接口：表结构 + 写入端冻结规则 + 响应信封。"""

import sqlite3

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.deps import get_current_user
from app.board import columns, first_board_auction, sources
from app.board.router import router as board_routes
from app.persistence.schema import init_immutable_db


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _seed_daily_limit(path: str, trade_date: str, limit_times: dict[str, int]) -> None:
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO daily_limit (trade_date, ts_code, limit_type, limit_times, close, name) VALUES (?,?,?,?,?,?)",
        [(trade_date, ts, "U", times, 10.0, ts) for ts, times in limit_times.items()],
    )
    conn.commit()
    conn.close()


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


def _read(path: str, trade_date: str) -> dict[str, dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    rows = {str(r["ts_code"]): dict(r) for r in conn.execute(
        "SELECT * FROM first_board_auction_snapshot WHERE trade_date = ?", (trade_date,)
    )}
    conn.close()
    return rows


def test_schema_creates_first_board_auction_snapshot(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    conn = sqlite3.connect(path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(first_board_auction_snapshot)")}
    conn.close()
    assert {
        "trade_date", "ts_code", "time", "pct_chg", "amount", "price", "auction_pct", "auction_amount"
    } <= cols


def test_update_snapshot_freezes_auction_columns_and_skips_prev_limit(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_daily_limit(path, "20260915", {"600001.SH": 1})  # 昨日涨停 → 排除
    auction = _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)

    first_board_auction.update_snapshot(
        "20260915", {"600488.SH": auction, "600001.SH": auction}
    )
    rows = _read(path, "20260915")
    assert set(rows) == {"600488.SH"}  # 昨日涨停的 600001 不入池
    assert rows["600488.SH"]["auction_pct"] == 10.07
    assert rows["600488.SH"]["pct_chg"] == 10.07
    assert rows["600488.SH"]["time"] == "09:25:00"

    # >= 09:30：只更新已入表行的实时列，冻结列不变、不新增行
    first_board_auction.update_snapshot(
        "20260915",
        {
            "600488.SH": _snap(_ns(10, 0), price=6.0, pre_close=5.36, amount=100.0, bid_p1=6.0, upper_limit=5.9),
            "600002.SH": _snap(_ns(10, 0), price=5.9, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9),
        },
    )
    rows = _read(path, "20260915")
    assert set(rows) == {"600488.SH"}
    row = rows["600488.SH"]
    assert row["time"] == "10:00:00"
    assert row["price"] == 6.0
    assert row["pct_chg"] == round((6.0 - 5.36) / 5.36 * 100, 2)
    assert row["auction_pct"] == 10.07  # 冻结
    assert row["amount"] == 100.0


def test_update_snapshot_requires_auction_at_limit(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    below = _snap(_ns(9, 25), price=5.5, pre_close=5.36, amount=0.0, bid_p1=5.5, upper_limit=5.9)
    first_board_auction.update_snapshot("20260915", {"600488.SH": below})
    assert _read(path, "20260915") == {}


def test_update_snapshot_uses_auction_price_before_match(monkeypatch, tmp_path):
    """09:25 前 shm last_price=0，竞价涨幅须用 bid_p1（虚拟撮合价）算，不能恒 null。"""
    path = _db(monkeypatch, tmp_path)
    # 09:20：尚无撮合，price=0、amount=0，仅 bid_p1 有效
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 20), price=0.0, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)},
    )
    row = _read(path, "20260915")["600488.SH"]
    assert row["pct_chg"] is None       # #6 实时：当前价缺失
    assert row["auction_pct"] == 10.07  # #12 竞价：用竞价价
    assert row["price"] == 5.9          # #11 最新价：竞价窗口内对齐 bid_p1
    assert row["auction_amount"] == 0.0

    # 09:25 撮合后：price/amount 就位，实时涨幅补齐，竞价列定格为撮合口径
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=1.2e7, bid_p1=5.9, upper_limit=5.9)},
    )
    row = _read(path, "20260915")["600488.SH"]
    assert row["pct_chg"] == 10.07
    assert row["auction_pct"] == 10.07
    assert row["auction_amount"] == 1.2e7
    assert row["amount"] == 1.2e7


def test_build_rows_falls_back_to_auction_pct_during_auction(monkeypatch, tmp_path):
    """竞价窗口内 #6 实时涨幅缺失时，读侧降级用同源的竞价涨幅（契约 §2 #6）。"""
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 20), price=0.0, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)},
    )
    row = first_board_auction.build_rows("20260915")[0]
    assert row["pct_chg"] == 10.07
    assert row["auction_pct"] == 10.07


def test_update_snapshot_drops_transient_flash_at_match(monkeypatch, tmp_path):
    """09:25 前闪现涨停价、09:25 撮合未涨停的临时行，在撮合后被删除。"""
    path = _db(monkeypatch, tmp_path)
    # 09:20：虚拟竞价价触涨停 → 先入实时观察列表
    first_board_auction.update_snapshot(
        "20260915",
        {"000509.SZ": _snap(_ns(9, 20), price=0.0, pre_close=3.76, amount=0.0, bid_p1=4.14, upper_limit=4.14)},
    )
    assert "000509.SZ" in _read(path, "20260915")

    # 09:26：撮合价 3.77（+0.27%）< 涨停价 4.14 → 临时行删除
    first_board_auction.update_snapshot(
        "20260915",
        {"000509.SZ": _snap(_ns(9, 26), price=3.77, pre_close=3.76, amount=1.6e6, bid_p1=3.77, upper_limit=4.14)},
    )
    assert _read(path, "20260915") == {}


def test_update_snapshot_keeps_confirmed_match_at_limit(monkeypatch, tmp_path):
    """09:20 入池、09:25 撮合价仍 ≥ 涨停价 → 保留，且冻结列用撮合口径。"""
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 20), price=0.0, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)},
    )
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=1.8e7, bid_p1=5.9, upper_limit=5.9)},
    )
    row = _read(path, "20260915")["600488.SH"]
    assert row["auction_pct"] == 10.07
    assert row["auction_amount"] == 1.8e7
    assert row["time"] == "09:25:00"


def test_update_snapshot_confirm_uses_match_price_when_bid_below_limit(monkeypatch, tmp_path):
    """09:25 撮合价=涨停价、但 bid_p1 略低于涨停价（如 000910：8.34 vs 8.33）→ 仍须确认并冻结竞价金额。"""
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"000910.SZ": _snap(_ns(9, 24, 57), price=0.0, pre_close=7.58, amount=0.0, bid_p1=8.34, upper_limit=8.34)},
    )
    first_board_auction.update_snapshot(
        "20260915",
        {"000910.SZ": _snap(_ns(9, 25), price=8.34, pre_close=7.58, amount=95720682.0, bid_p1=8.33, upper_limit=8.34)},
    )
    row = _read(path, "20260915")["000910.SZ"]
    assert row["auction_pct"] == 10.03
    assert row["auction_amount"] == 95720682.0


def test_update_snapshot_ignores_uninitialized_slot(monkeypatch, tmp_path):
    """槽已登记 symbol 但本 tick 未写入（tick_time_ns=0）时，不得用空值覆盖已入表行。"""
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)},
    )
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(0, price=0.0, pre_close=0.0, amount=0.0, bid_p1=0.0, upper_limit=0.0)},
    )
    row = _read(path, "20260915")["600488.SH"]
    assert row["time"] == "09:25:00"
    assert row["price"] == 5.9
    assert row["pct_chg"] == 10.07


def test_build_panels_reuses_board_panels_shape(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)},
    )
    result = first_board_auction.build_panels("20260915")

    assert result["date"] == "20260915"
    assert [group["id"] for group in result["groups"]] == ["first", "consecutive", "capacity", "news"]
    assert "market_time" not in result and "session" not in result  # 新端点不返回这两个字段

    tables = {t["id"]: t for group in result["groups"][:3] for t in group["tables"]}
    assert tables["first_board_auction"]["count"] == 1
    assert tables["first_board_auction"]["seal_rate"] is None
    assert tables["first_board_intraday"]["count"] == 0
    assert result["groups"][3]["tables"][0]["rows"] == []
    for group in result["groups"]:
        assert group["metrics"]["open_pct"] is None
        assert group["metrics"]["status"] == "监控中"

    row = tables["first_board_auction"]["rows"][0]
    assert set(columns.FIELDS) <= set(row)
    assert row["auction_pct"] == 10.07  # 竞价表：取自己 <09:30 从实时行情冻结的值
    assert row["amount"] == 0.0


def test_auction_table_uses_own_realtime_auction_columns(monkeypatch, tmp_path):
    """竞价表的 `#12/#13` 来自**实时行情**（写入端 `<09:30` 冻结），不关联 `auction_limit`。"""
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)},
    )
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO auction_limit (trade_date, ts_code, bid_p, bid_v, upper_limit, time, pre_close, pct_chg, amount) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        ("20260915", "600488.SH", 9.9, 1, 9.9, "09:25:00", 5.36, 8.88, 3.3e7),
    )
    conn.commit()
    conn.close()

    row = first_board_auction.build_rows("20260915")[0]
    assert row["auction_pct"] == 10.07  # 自己的实时冻结值，不是 auction_limit 的 8.88
    assert row["auction_amount"] == 0.0


def test_first_board_auction_endpoint_merges_auction_and_intraday(monkeypatch, tmp_path):
    """端点合并两个 builder：首板竞价01 + 首板盘中03 同时返回，其余表空。"""
    _db(monkeypatch, tmp_path)
    monkeypatch.setattr(sources, "latest_trade_date", lambda: "20260915")

    from app.board import first_board_intraday

    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)},
    )
    first_board_intraday.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=1.5e8, bid_p1=11.0, upper_limit=11.0)},
    )

    app = FastAPI()
    app.include_router(board_routes)
    app.dependency_overrides[get_current_user] = lambda: object()

    response = TestClient(app).get("/board/first-board-auction?date=20260915")
    assert response.status_code == 200
    payload = response.json()
    assert payload["date"] == "20260915"
    assert "market_time" not in payload and "session" not in payload
    assert [group["id"] for group in payload["groups"]] == ["first", "consecutive", "capacity", "news"]

    tables = {t["id"]: t for group in payload["groups"][:3] for t in group["tables"]}
    assert tables["first_board_auction"]["count"] == 1
    assert tables["first_board_intraday"]["count"] == 1
    assert tables["first_board_intraday"]["rows"][0]["row_id"] == "600001.SH"
    assert tables["consecutive_auction"]["count"] == 0


def test_first_board_auction_default_date_uses_latest_trade_date(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    monkeypatch.setattr(sources, "latest_trade_date", lambda: "20260911")

    app = FastAPI()
    app.include_router(board_routes)
    app.dependency_overrides[get_current_user] = lambda: object()

    response = TestClient(app).get("/board/first-board-auction")
    assert response.status_code == 200
    assert response.json()["date"] == "20260911"
