"""首板竞价01 新接口：表结构 + 写入端冻结规则 + 响应信封。"""

import sqlite3

from app.board import _snapshot_common, broadcast, columns, first_board_auction, sources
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


def _seed_seal_prob(path: str, trade_date: str, codes: list[str], prob: float = 0.9) -> None:
    """看板展示门槛（>=75%）测试前置：给指定标的写入封板概率。"""
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO strategy_score "
        "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        [(trade_date, code, "limit_up_v1", 50.0, prob, "2026-09-15T10:00:00+08:00") for code in codes],
    )
    conn.commit()
    conn.close()


def _ns(hour: int, minute: int, second: int = 0) -> int:
    return (hour * 3600 + minute * 60 + second) * 1_000_000_000


def _snap(ns: int, price: float, pre_close: float, amount: float, bid_p1: float, upper_limit: float,
          bid_v1: float | None = None) -> dict:
    snap = {
        "tick_time_ns": ns,
        "price": price,
        "pre_close": pre_close,
        "amount": amount,
        "bid_p1": bid_p1,
        "upper_limit": upper_limit,
    }
    if bid_v1 is not None:
        snap["bid_v1"] = bid_v1
    return snap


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
    assert row["time"] == "09:25:00"  # 冻结在首次入池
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
    assert row["auction_amount"] is None  # 未提供 bid_v1 → 缺失写 NULL（契约 §2.1，不得 0.0 兜底）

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


def test_update_snapshot_uses_virtual_amount_before_match(monkeypatch, tmp_path):
    """09:15–09:25 未撮合：金额/竞价金额 = 虚拟撮合金额 bid_p1 × bid_v1；09:25 后改真实累计成交额。"""
    path = _db(monkeypatch, tmp_path)
    # 09:20：累计成交额=0，但虚拟撮合价 × 虚拟匹配量 有效
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 20), price=0.0, pre_close=5.36, amount=0.0,
                            bid_p1=5.9, upper_limit=5.9, bid_v1=2_000_000)},
    )
    row = _read(path, "20260915")["600488.SH"]
    assert row["amount"] == 5.9 * 2_000_000
    assert row["auction_amount"] == 5.9 * 2_000_000

    # 09:25 撮合后：改用真实累计成交额（amount）
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=1.2e7,
                            bid_p1=5.9, upper_limit=5.9, bid_v1=1_800_000)},
    )
    row = _read(path, "20260915")["600488.SH"]
    assert row["amount"] == 1.2e7
    assert row["auction_amount"] == 1.2e7


def test_update_snapshot_keeps_when_bid_falls_below_limit(monkeypatch, tmp_path):
    """09:15 起触涨停入池后跌出涨停价不再删除（只增不删），实时列继续更新。"""
    path = _db(monkeypatch, tmp_path)
    # 09:15 起触涨停 → 入池
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 20), price=0.0, pre_close=5.36, amount=0.0,
                            bid_p1=5.9, upper_limit=5.9, bid_v1=1_000_000)},
    )
    assert "600488.SH" in _read(path, "20260915")
    # 09:22 跌回涨停价下方（bid_p1=5.8 < 5.9）→ 保留，不删除；实时列/金额继续更新
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 22), price=0.0, pre_close=5.36, amount=0.0,
                            bid_p1=5.8, upper_limit=5.9, bid_v1=800_000)},
    )
    rows = _read(path, "20260915")
    assert set(rows) == {"600488.SH"}
    row = rows["600488.SH"]
    assert row["time"] == "09:20:00"  # 冻结在首次入池
    assert row["price"] == 5.8
    assert row["amount"] == 5.8 * 800_000


def test_auction_entry_starts_at_0915(monkeypatch, tmp_path):
    """09:15:00 起才判定竞价入池；09:14:59 之前不判定。"""
    path = _db(monkeypatch, tmp_path)
    before = _snap(_ns(9, 14, 59), price=0.0, pre_close=5.36, amount=0.0,
                   bid_p1=5.9, upper_limit=5.9, bid_v1=1_000_000)
    first_board_auction.update_snapshot("20260915", {"600488.SH": before})
    assert _read(path, "20260915") == {}  # 09:14:59 尚未进入竞价判定窗口

    at_start = _snap(_ns(9, 15), price=0.0, pre_close=5.36, amount=0.0,
                     bid_p1=5.9, upper_limit=5.9, bid_v1=1_000_000)
    first_board_auction.update_snapshot("20260915", {"600488.SH": at_start})
    rows = _read(path, "20260915")
    assert set(rows) == {"600488.SH"}
    assert rows["600488.SH"]["time"] == "09:15:00"


def test_build_rows_falls_back_to_auction_pct_during_auction(monkeypatch, tmp_path):
    """竞价窗口内 #6 实时涨幅缺失时，读侧降级用同源的竞价涨幅（契约 §2 #6）。"""
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 20), price=0.0, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)},
    )
    _seed_seal_prob(path, "20260915", ["600488.SH"])
    row = first_board_auction.build_rows("20260915")[0]
    assert row["pct_chg"] == 10.07
    assert row["auction_pct"] == 10.07


def test_update_snapshot_keeps_transient_flash_at_match(monkeypatch, tmp_path):
    """09:25 前闪现涨停价、撮合未涨停：只增不删，保留并把冻结列定为 09:25 撮合口径。"""
    path = _db(monkeypatch, tmp_path)
    # 09:20：虚拟竞价价触涨停 → 入池
    first_board_auction.update_snapshot(
        "20260915",
        {"000509.SZ": _snap(_ns(9, 20), price=0.0, pre_close=3.76, amount=0.0, bid_p1=4.14, upper_limit=4.14)},
    )
    assert "000509.SZ" in _read(path, "20260915")

    # 09:25:10：撮合价 3.77（+0.27%）< 涨停价 4.14 → 不删除；冻结列写 09:25 撮合口径
    first_board_auction.update_snapshot(
        "20260915",
        {"000509.SZ": _snap(_ns(9, 25, 10), price=3.77, pre_close=3.76, amount=1.6e6, bid_p1=3.77, upper_limit=4.14)},
    )
    row = _read(path, "20260915")["000509.SZ"]
    assert row["time"] == "09:20:00"  # 冻结在首次入池
    assert row["auction_pct"] == round((3.77 - 3.76) / 3.76 * 100, 2)
    assert row["auction_amount"] == 1.6e6


def test_update_snapshot_keeps_confirmed_match_at_limit(monkeypatch, tmp_path):
    """09:15 起入池、09:25 撮合价仍 ≥ 涨停价 → 保留，且冻结列用撮合口径。"""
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
    assert row["time"] == "09:20:00"  # 冻结在首次入池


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


def test_update_snapshot_no_new_rows_after_settle(monkeypatch, tmp_path):
    """09:30 撮合结算后名单冻结：即使撮合价达标也不再新增行，只更新已知行的字段。"""
    path = _db(monkeypatch, tmp_path)
    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=1.0e7, bid_p1=5.9, upper_limit=5.9)},
    )
    assert set(_read(path, "20260915")) == {"600488.SH"}
    # 09:31（结算窗口后）：新票 600999 撮合价达标也不得入表；已知行只更新实时列
    first_board_auction.update_snapshot(
        "20260915",
        {
            "600488.SH": _snap(_ns(9, 31), price=6.0, pre_close=5.36, amount=2.0e7, bid_p1=6.0, upper_limit=5.9),
            "600999.SH": _snap(_ns(9, 31), price=5.9, pre_close=5.36, amount=1.0e7, bid_p1=5.9, upper_limit=5.9),
        },
    )
    rows = _read(path, "20260915")
    assert set(rows) == {"600488.SH"}
    assert rows["600488.SH"]["price"] == 6.0
    assert rows["600488.SH"]["auction_pct"] == 10.07  # 冻结在 09:25 撮合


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
    _seed_seal_prob(path, "20260915", ["600488.SH"])
    result = first_board_auction.build_panels("20260915")

    assert result["date"] == "20260915"
    assert [group["id"] for group in result["groups"]] == [
        "user_strategy", "first", "consecutive", "capacity", "news"
    ]
    assert "market_time" not in result and "session" not in result  # 新端点不返回这两个字段

    tables = {t["id"]: t for group in result["groups"] if group["id"] != "news" for t in group["tables"]}
    assert tables["first_board_auction"]["count"] == 1
    assert tables["first_board_auction"]["seal_rate"] is None
    assert tables["first_board_intraday"]["count"] == 0
    assert result["groups"][-1]["tables"][0]["rows"] == []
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
    _seed_seal_prob(path, "20260915", ["600488.SH"])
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


def test_build_panels_merges_auction_and_intraday(monkeypatch, tmp_path):
    """全量构建合并两个 builder：首板竞价01 + 首板盘中03 同时返回，其余表空。"""
    path = _db(monkeypatch, tmp_path)
    monkeypatch.setattr(sources, "panels_trade_date", lambda: "20260915")

    from app.board import first_board_intraday

    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)},
    )
    first_board_intraday.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=1.5e8, bid_p1=11.0, upper_limit=11.0)},
    )
    _seed_seal_prob(path, "20260915", ["600488.SH", "600001.SH"])

    payload = broadcast.build_panels()
    assert payload["date"] == "20260915"
    assert "market_time" not in payload and "session" not in payload
    assert [group["id"] for group in payload["groups"]] == [
        "user_strategy", "first", "consecutive", "capacity", "news"
    ]

    tables = {t["id"]: t for group in payload["groups"] if group["id"] != "news" for t in group["tables"]}
    assert tables["first_board_auction"]["count"] == 1
    assert tables["first_board_intraday"]["count"] == 1
    assert tables["first_board_intraday"]["rows"][0]["row_id"] == "600001.SH"
    assert tables["consecutive_auction"]["count"] == 0


def test_build_panels_default_date_uses_panels_trade_date(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    monkeypatch.setattr(sources, "panels_trade_date", lambda: "20260911")

    assert broadcast.build_panels()["date"] == "20260911"


def test_envelope_group_metrics_use_day_prices_and_row_price(monkeypatch, tmp_path):
    """组级四价（契约 §3.2）：开/高/低取当日开高低价，收取行内「最新价」列，等权平均。

    与 board SSE 组装（`_snapshot_common.envelope`）同一口径，`first_board_auction` 与 `first_board_intraday`
    属同一组 → 标的去重后一起平均。
    """
    path = _db(monkeypatch, tmp_path)
    monkeypatch.setattr(sources, "panels_trade_date", lambda: "20260915")
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO stock_status (trade_date, ts_code, price, pre_close, open, high, low) VALUES (?,?,?,?,?,?,?)",
        [
            ("20260915", "600488.SH", 5.9, 5.36, 5.50, 5.90, 5.40),
            ("20260915", "600001.SH", 11.0, 10.0, 10.5, 11.0, 10.2),
        ],
    )
    conn.commit()
    conn.close()

    from app.board import first_board_intraday

    first_board_auction.update_snapshot(
        "20260915",
        {"600488.SH": _snap(_ns(9, 25), price=5.9, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)},
    )
    first_board_intraday.update_snapshot(
        "20260915",
        {"600001.SH": _snap(_ns(10, 0), price=11.0, pre_close=10.0, amount=1.5e8, bid_p1=11.0, upper_limit=11.0)},
    )
    _seed_seal_prob(path, "20260915", ["600488.SH", "600001.SH"])

    first_group = next(g for g in broadcast.build_panels()["groups"] if g["id"] == "first")
    metrics = first_group["metrics"]
    # 开：(5.50/5.36-1)*100=2.612 → 2.61 ；(10.5/10-1)*100=5.0 → 均值 3.81
    assert metrics["open_pct"] == 3.81
    # 高：(5.90/5.36-1)*100=10.07 ；10.0 → 均值 10.04
    assert metrics["high_pct"] == 10.04
    # 低：(5.40/5.36-1)*100=0.75 ；(10.2/10-1)*100=2.0 → 均值 1.37
    assert metrics["low_pct"] == 1.37
    # 收：行内 price 5.9/5.36 与 11.0/10.0 → 均值 10.04
    assert metrics["close_pct"] == 10.04
    assert metrics["emotion"] is None and metrics["position"] is None
    assert metrics["status"] == "监控中"

    # 其余组（含 user_strategy 固定来源组）无标的 → 四项皆 null（不是 0）
    for group in broadcast.build_panels()["groups"]:
        if group["id"] == "first":
            continue
        assert group["metrics"]["open_pct"] is None
        assert group["metrics"]["close_pct"] is None


def test_first_board_auction_time_based_seal_prob_threshold(monkeypatch, tmp_path):
    """首板竞价：09:15–09:20 用更高门槛，09:20 后用更低门槛。"""
    path = _db(monkeypatch, tmp_path)
    monkeypatch.setattr(_snapshot_common, "ADMITTED_LATCH_ENABLED", False)
    monkeypatch.setattr(_snapshot_common, "AUCTION_EARLY_MIN_SEAL_PROB", 0.82)
    monkeypatch.setattr(_snapshot_common, "AUCTION_LATE_MIN_SEAL_PROB", 0.70)

    early = _snap(_ns(9, 16), price=0.0, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)
    late = _snap(_ns(9, 21), price=0.0, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)
    first_board_auction.update_snapshot(
        "20260915",
        {
            "600001.SH": early,   # 09:16, prob 0.75 -> 早盘低概率，隐藏
            "600002.SH": early,   # 09:16, prob 0.85 -> 早盘高概率，展示
            "600003.SH": late,    # 09:21, prob 0.65 -> 晚盘低概率，隐藏
            "600004.SH": late,    # 09:21, prob 0.75 -> 晚盘达标，展示
        },
    )
    _seed_seal_prob(path, "20260915", ["600001.SH"], 0.75)
    _seed_seal_prob(path, "20260915", ["600002.SH"], 0.85)
    _seed_seal_prob(path, "20260915", ["600003.SH"], 0.65)
    _seed_seal_prob(path, "20260915", ["600004.SH"], 0.75)

    rows = first_board_auction.build_rows("20260915")
    assert {row["row_id"] for row in rows} == {"600002.SH", "600004.SH"}


def test_auction_threshold_applies_to_both_auction_tables(monkeypatch):
    monkeypatch.setattr(_snapshot_common, "AUCTION_EARLY_MIN_SEAL_PROB", 0.82)
    monkeypatch.setattr(_snapshot_common, "AUCTION_LATE_MIN_SEAL_PROB", 0.70)
    for table in (
        "first_board_auction_snapshot",
        "consecutive_auction_snapshot",
    ):
        assert _snapshot_common.auction_min_seal_prob(table, "09:15:05") == 0.82
        assert _snapshot_common.auction_min_seal_prob(table, "09:20:00") == 0.70
    assert _snapshot_common.auction_min_seal_prob(
        "first_board_intraday_snapshot", "09:15:05"
    ) == _snapshot_common.MIN_SEAL_PROB


def test_auction_freeze_at_0930_keeps_membership(monkeypatch, tmp_path):
    """首板竞价 09:30 冻结：后续新增/分数下降都不改变展示成员。"""
    path = _db(monkeypatch, tmp_path)
    monkeypatch.setattr(_snapshot_common, "ADMITTED_LATCH_ENABLED", False)
    monkeypatch.setattr(_snapshot_common, "AUCTION_EARLY_MIN_SEAL_PROB", 0.82)
    monkeypatch.setattr(_snapshot_common, "AUCTION_LATE_MIN_SEAL_PROB", 0.70)

    early = _snap(_ns(9, 16), price=0.0, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)
    first_board_auction.update_snapshot("20260915", {"600001.SH": early})
    _seed_seal_prob(path, "20260915", ["600001.SH"], 0.90)

    _snapshot_common.freeze_auction_tables("20260915")
    assert sources.load_auction_frozen(
        "first_board_auction_snapshot", "20260915"
    ) == frozenset({"600001.SH"})

    # 冻结后：新增一只高概率票，不进入展示
    late = _snap(_ns(9, 25), price=0.0, pre_close=5.36, amount=0.0, bid_p1=5.9, upper_limit=5.9)
    first_board_auction.update_snapshot("20260915", {"600002.SH": late})
    _seed_seal_prob(path, "20260915", ["600002.SH"], 0.99)
    # 冻结成员分数跌到 0.1，仍保留
    conn = sqlite3.connect(path)
    conn.execute(
        "UPDATE strategy_score SET seal_prob = 0.1 "
        "WHERE trade_date = '20260915' AND ts_code = '600001.SH'"
    )
    conn.commit()
    conn.close()

    rows = first_board_auction.build_rows("20260915")
    assert {row["row_id"] for row in rows} == {"600001.SH"}
