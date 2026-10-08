"""score worker 单测：latest 合并 / 组行（必需列齐全性）/ UPSERT 幂等 / 一轮统计。"""

import sqlite3

import app.score.worker as w

DDL = (
    "CREATE TABLE strategy_score ("
    "trade_date TEXT, ts_code TEXT, strategy_id TEXT, score REAL, seal_prob REAL,"
    " updated_at TEXT, PRIMARY KEY(trade_date, ts_code, strategy_id))"
)
REQ = ["limit_up_amount.value", "limit_up_cancel.value", "limit_up_cancel.cancel_count"]


def _frame(name, symbol, values, ts=1):
    return {"name": name, "symbol": symbol, "ts": ts, "values": [[k, v] for k, v in values]}


def _db(tmp_path):
    p = tmp_path / "imm.db"
    c = sqlite3.connect(p)
    c.execute(DDL)
    c.commit()
    c.close()
    return str(p)


def test_update_latest_overwrites():
    latest = {}
    assert w.update_latest(latest, [_frame("a", "X.SZ", [("value", 1)])]) == 1
    w.update_latest(latest, [_frame("a", "X.SZ", [("value", 2)])])
    assert latest[("a", "X.SZ")]["values"] == [["value", 2.0]] or latest[("a", "X.SZ")]["values"] == [["value", 2]]
    assert len(latest) == 1


def test_build_rows_requires_all_columns():
    latest = {
        ("limit_up_amount", "600000.SH"): _frame("limit_up_amount", "600000.SH", [("value", 10.0)]),
        ("limit_up_cancel", "600000.SH"): _frame(
            "limit_up_cancel", "600000.SH", [("value", 3.0), ("cancel_count", 7)]),
        # 缺 limit_up_cancel 全部字段 → 不完整
        ("limit_up_amount", "000001.SZ"): _frame("limit_up_amount", "000001.SZ", [("value", 5.0)]),
    }
    rows, incomplete = w.build_rows(latest, "20260909", REQ)
    assert incomplete == 1
    assert len(rows) == 1
    r = rows[0]
    assert r["date"] == 20260909 and r["symbol"] == "600000.SH"
    assert r["limit_up_amount.value"] == 10.0
    assert r["limit_up_cancel.cancel_count"] == 7.0


def test_upsert_is_idempotent(tmp_path):
    db = _db(tmp_path)
    preds = [("600000.SH", 88.0, 0.76)]
    assert w.upsert_scores(db, "20260909", "", preds) == 1
    assert w.upsert_scores(db, "20260909", "", preds) == 1   # 再来一次
    c = sqlite3.connect(db)
    assert c.execute("select count(*) from strategy_score").fetchone()[0] == 1
    assert c.execute("select score, seal_prob, strategy_id from strategy_score").fetchone() == (88.0, 0.76, "")
    c.close()


def test_upsert_updates_value_on_conflict(tmp_path):
    db = _db(tmp_path)
    w.upsert_scores(db, "20260909", "", [("600000.SH", 1.0, 0.1)])
    w.upsert_scores(db, "20260909", "", [("600000.SH", 2.0, 0.2)])
    c = sqlite3.connect(db)
    assert c.execute("select score, seal_prob from strategy_score").fetchone() == (2.0, 0.2)
    assert c.execute("select count(*) from strategy_score").fetchone()[0] == 1
    c.close()


def test_process_cycle_end_to_end_with_fake_predictor(tmp_path):
    db = _db(tmp_path)
    latest = {
        ("limit_up_amount", "600000.SH"): _frame("limit_up_amount", "600000.SH", [("value", 10.0)]),
        ("limit_up_cancel", "600000.SH"): _frame(
            "limit_up_cancel", "600000.SH", [("value", 3.0), ("cancel_count", 7)]),
        ("limit_up_amount", "000001.SZ"): _frame("limit_up_amount", "000001.SZ", [("value", 5.0)]),
    }
    seen = {}

    def fake_predict(rows):
        seen["n"] = len(rows)
        return [(r["symbol"], 42.0, 0.5) for r in rows]

    stats = w.process_cycle(latest, "20260909", REQ, fake_predict, db, "")
    assert seen["n"] == 1
    assert stats == {"rows": 1, "incomplete": 1, "written": 1}
    c = sqlite3.connect(db)
    assert c.execute("select ts_code, score, seal_prob, trade_date from strategy_score").fetchone() == (
        "600000.SH", 42.0, 0.5, "20260909")
    c.close()


def test_process_cycle_no_rows(tmp_path):
    db = _db(tmp_path)
    stats = w.process_cycle({}, "20260909", REQ, lambda rows: [], db, "")
    assert stats == {"rows": 0, "incomplete": 0, "written": 0}


def test_process_cycle_ranks_full_market_then_filters_pool(tmp_path):
    """score 取「每日截面排名分」：模型须在全量行上排名，落库只保留 board 可见池。"""
    db = _db(tmp_path)
    latest = {
        ("limit_up_amount", "600000.SH"): _frame("limit_up_amount", "600000.SH", [("value", 10.0)]),
        ("limit_up_cancel", "600000.SH"): _frame(
            "limit_up_cancel", "600000.SH", [("value", 3.0), ("cancel_count", 7)]),
        ("limit_up_amount", "000001.SZ"): _frame("limit_up_amount", "000001.SZ", [("value", 5.0)]),
        ("limit_up_cancel", "000001.SZ"): _frame(
            "limit_up_cancel", "000001.SZ", [("value", 3.0), ("cancel_count", 7)]),
    }
    seen = {}

    def fake_predict(rows):
        seen["symbols"] = [r["symbol"] for r in rows]
        return [(r["symbol"], float(i), 0.5) for i, r in enumerate(rows)]

    stats = w.process_cycle(latest, "20260909", REQ, fake_predict, db, "", pool={"000001.SZ"})
    assert len(seen["symbols"]) == 2        # 全量预测（截面排名用）
    assert stats == {"rows": 2, "incomplete": 0, "written": 1}
    c = sqlite3.connect(db)
    assert c.execute("select ts_code from strategy_score").fetchall() == [("000001.SZ",)]
    c.close()


def test_make_predict_fn_maps_score_to_rank():
    """score ← next_open_to_limit_rank，seal_prob ← prob_limit_close；gain 不参与得分。"""
    import pandas as pd

    class FakeModel:
        def predict(self, df, skip_invalid=False):
            return pd.DataFrame({
                "symbol": df["symbol"],
                "prob_limit_close": [0.8] * len(df),
                "next_open_to_limit_gain": [99.0] * len(df),
                "next_open_to_limit_rank": [50.0] * len(df),
            })

    out = w.make_predict_fn(FakeModel())([{"symbol": "600000.SH"}])
    assert out == [("600000.SH", 50.0, 0.8)]


def test_segment_uid_missing_and_present(tmp_path):
    f = tmp_path / "flink"
    assert w.segment_uid(str(f)) is None
    f.write_text("/qsg_1_2\n")
    assert w.segment_uid(str(f)) == "/qsg_1_2"


def test_board_pool_union_and_missing_tables(tmp_path):
    import sqlite3
    db = tmp_path / "imm.db"
    c = sqlite3.connect(db)
    for t in w.BOARD_TABLES:
        c.execute(f"CREATE TABLE {t} (trade_date TEXT, ts_code TEXT)")
    c.execute("INSERT INTO first_board_intraday_snapshot VALUES ('20260910','000001.SZ')")
    c.execute("INSERT INTO capacity_mode_snapshot VALUES ('20260910','600000.SH')")
    c.execute("INSERT INTO first_board_intraday_snapshot VALUES ('20260909','999999.SZ')")  # 其它日期
    c.commit(); c.close()
    assert w.board_pool(str(db), "20260910") == {"000001.SZ", "600000.SH"}
    # 表不存在 / 库不存在 → 返回空集合，不抛
    assert w.board_pool(str(tmp_path / "missing.db"), "20260910") == set()


# ── 「0 是合法值」与「0 占位」开关 ────────────────────────────────────────────
def test_zero_is_a_valid_value():
    """实测：`0`（以及负数）不是缺失值，会被当成真实因子值参与打分。

    只把 None / 字段缺失 / 信号缺失 / 不可转 float 判为不完整。
    """
    latest = {
        ("limit_up_amount", "600000.SH"): _frame("limit_up_amount", "600000.SH", [("value", 0.0)]),
        ("limit_up_cancel", "600000.SH"): _frame(
            "limit_up_cancel", "600000.SH", [("value", -1.0), ("cancel_count", 0)]),
    }
    rows, incomplete = w.build_rows(latest, "20260909", REQ)
    assert incomplete == 0
    assert len(rows) == 1
    assert rows[0]["limit_up_amount.value"] == 0.0
    assert rows[0]["limit_up_cancel.value"] == -1.0
    assert rows[0]["limit_up_cancel.cancel_count"] == 0.0


def test_placeholder_zero_off_by_default():
    """占位开关默认关闭：`PLACEHOLDER_ZERO_FIELDS` 为空 → 0 仍按真实值处理。"""
    assert w.PLACEHOLDER_ZERO_FIELDS == frozenset()
    assert w.is_placeholder("limit_up_cancel.value", 0.0) is False
    assert w.is_placeholder("limit_up_cancel.value", 1.0) is False
    assert w.is_placeholder("limit_up_cancel.value", None) is False


def test_placeholder_zero_field_marks_incomplete(monkeypatch):
    """开关打开：列进 `PLACEHOLDER_ZERO_FIELDS` 的列，值为 0 视同缺失 → 该 symbol 不打分。"""
    monkeypatch.setattr(w, "PLACEHOLDER_ZERO_FIELDS", frozenset({"limit_up_cancel.value"}))
    assert w.is_placeholder("limit_up_cancel.value", 0.0) is True
    assert w.is_placeholder("limit_up_cancel.value", 0.5) is False        # 非 0 不受影响
    assert w.is_placeholder("limit_up_amount.value", 0.0) is False        # 未列出的列不受影响

    def mk(amount, cancel_value):
        return {
            ("limit_up_amount", "600000.SH"): _frame(
                "limit_up_amount", "600000.SH", [("value", amount)]),
            ("limit_up_cancel", "600000.SH"): _frame(
                "limit_up_cancel", "600000.SH", [("value", cancel_value), ("cancel_count", 7)]),
        }

    assert w.build_rows(mk(10.0, 0.0), "20260909", REQ) == ([], 1)       # 0 → 占位 → 不完整
    rows, incomplete = w.build_rows(mk(10.0, 0.1), "20260909", REQ)       # 非 0 → 照常打分
    assert (len(rows), incomplete) == (1, 0)
