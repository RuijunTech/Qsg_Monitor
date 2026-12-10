"""封板风险页（``/board/seal-risk``）：名单/状态/概率组装 + 状态机 is_sealed。"""

import sqlite3

from app.board import seal_risk
from app.persistence.schema import init_immutable_db
from app.quote.models import QuoteTick
from app.sector.realtime import RealtimeCache

DATE = "20261204"


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _seed_rows(path: str) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executemany(
            "INSERT INTO stock_basic (ts_code, name) VALUES (?, ?)",
            [("600001.SH", "测试一"), ("600002.SZ", "测试二"), ("600003.SH", "测试三")],
        )
        conn.executemany(
            "INSERT INTO first_board_intraday_snapshot "
            "(trade_date, ts_code, time, pct_chg, amount, price) VALUES (?,?,?,?,?,?)",
            [
                (DATE, "600001.SH", "09:35:10", 10.0, 1e8, 11.0),
                (DATE, "600002.SZ", "10:01:00", 8.5, 2e8, 10.85),
            ],
        )
        conn.execute(
            "INSERT INTO consecutive_intraday_snapshot "
            "(trade_date, ts_code, time, pct_chg, amount, price) VALUES (?,?,?,?,?,?)",
            (DATE, "600003.SH", "09:31:00", 10.0, 3e8, 22.0),
        )
        # 准入主模型字段 + 炸板率列（走真实 key 解析，不 monkeypatch 常量）
        conn.execute(
            "UPDATE model_registry SET admission_output = 'limit_up_v3.seal_prob' "
            "WHERE model_id = 'limit_up_v1'"
        )
        conn.execute(
            "INSERT INTO board_model_column "
            "(column_key, model_id, output_name, label, display_order, format, sortable, enabled) "
            "VALUES ('seal_open.seal_open_prob', 'seal_open', 'seal_open_prob', "
            "'炸板率', 99, 'prob', 1, 1)"
        )
        conn.executemany(
            "INSERT INTO model_score_latest "
            "(trade_date, ts_code, model_id, output_name, model_version, value) "
            "VALUES (?,?,?,?,?,?)",
            [
                (DATE, "600001.SH", "limit_up_v3", "seal_prob", "v1", 0.91),
                (DATE, "600001.SH", "seal_open", "seal_open_prob", "v1", 0.12),
                (DATE, "600002.SZ", "limit_up_v3", "seal_prob", "v1", 0.60),
                (DATE, "600002.SZ", "seal_open", "seal_open_prob", "v1", 0.77),
                (DATE, "600003.SH", "limit_up_v3", "seal_prob", "v1", 0.83),
                (DATE, "600003.SH", "seal_open", "seal_open_prob", "v1", 0.05),
            ],
        )
        conn.commit()
    finally:
        conn.close()


def _patch_states(monkeypatch) -> None:
    """不启引擎：直接给状态（live 优先、fallback 兜底）。"""
    monkeypatch.setattr(seal_risk, "_live_states", lambda _date: {})
    monkeypatch.setattr(
        seal_risk,
        "_fallback_states",
        lambda _date: {
            "600001.SH": {
                "touch_time": "09:35:10",
                "seal_time": "09:35:12",
                "seal_state": "首封",
                "is_sealed": True,
                "price": 11.0,
                "pct_chg": 10.0,
            },
            "600002.SZ": {
                "touch_time": "10:01:00",
                "seal_time": "",
                "seal_state": "触板未封",
                "is_sealed": False,
                "price": 10.85,
                "pct_chg": 8.5,
            },
            # 600003 无状态 → 触板时间回落表内 time，炸板率/状态为空
        },
    )


def test_build_rows_joins_scores_and_suppresses_seal_open(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_rows(path)
    _patch_states(monkeypatch)

    rows = seal_risk.build_rows(DATE)
    by_code = {row["ts_code"]: row for row in rows}
    assert set(by_code) == {"600001.SH", "600002.SZ", "600003.SH"}

    sealed = by_code["600001.SH"]
    assert sealed["name"] == "测试一"
    assert sealed["touch_time"] == "09:35:10"
    assert sealed["seal_time"] == "09:35:12"
    assert sealed["seal_prob"] == 0.91
    assert sealed["seal_open_prob"] == 0.12  # 仍封着 → 展示
    assert sealed["seal_state"] == "首封"
    assert sealed["is_sealed"] is True
    assert sealed["price"] == 11.0 and sealed["pct_chg"] == 10.0

    unsealed = by_code["600002.SZ"]
    assert unsealed["seal_prob"] == 0.60
    assert unsealed["seal_open_prob"] is None  # 触板未封 → 炸板率不展示（模型有分也不取）
    assert unsealed["seal_time"] is None

    no_state = by_code["600003.SH"]
    assert no_state["touch_time"] == "09:31:00"  # 回落表内首次入池时间
    assert no_state["seal_time"] is None
    assert no_state["seal_open_prob"] is None
    assert no_state["seal_state"] == ""
    assert no_state["price"] is None


def test_build_rows_sorts_by_seal_prob_desc_none_last(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_rows(path)
    _patch_states(monkeypatch)
    conn = sqlite3.connect(path)
    try:
        # 一只没出分的票：必须排最后
        conn.execute(
            "INSERT INTO first_board_intraday_snapshot "
            "(trade_date, ts_code, time, pct_chg, amount, price) VALUES (?,?,?,?,?,?)",
            (DATE, "600004.SH", "09:40:00", 7.0, 1e7, 9.0),
        )
        conn.commit()
    finally:
        conn.close()

    rows = seal_risk.build_rows(DATE)
    assert [row["ts_code"] for row in rows] == [
        "600001.SH",  # 0.91
        "600003.SH",  # 0.83
        "600002.SZ",  # 0.60
        "600004.SH",  # 无分
    ]
    assert rows[-1]["seal_prob"] is None


def test_build_payload_envelope(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_rows(path)
    _patch_states(monkeypatch)

    payload = seal_risk.build_payload(DATE)
    assert payload["date"] == DATE
    assert len(payload["rows"]) == 3
    assert payload["updated_at"]


def _tick(time: str, price: float, high: float, *, bid_v1: int = 100000) -> QuoteTick:
    return QuoteTick(
        code="600001",
        time=time,
        price=price,
        pre_close=9.0,
        open=9.5,
        high=high,
        low=9.0,
        upper_limit=10.0,
        lower_limit=8.0,
        recv_idx=0,
        bid_p1=10.0,
        bid_v1=bid_v1,
    )


def test_seal_state_machine_exposes_is_sealed_and_label():
    cache = RealtimeCache({})
    # 触板未封
    rt = cache.update(_tick("09:35:00", 9.90, 10.0))
    assert rt.is_touched is True
    assert rt.first_touch_time == "09:35:00"
    assert rt.is_sealed is False
    assert rt.seal_state == "触板未封"
    # 首封
    rt = cache.update(_tick("09:36:00", 10.0, 10.0))
    assert rt.is_sealed is True
    assert rt.first_seal_time == "09:36:00"
    assert rt.seal_state == "首封"
    # 炸板
    rt = cache.update(_tick("09:40:00", 9.95, 10.0))
    assert rt.is_sealed is False
    assert rt.zhaban_count == 1
    assert rt.seal_state == "炸板×1"
    # 回封
    rt = cache.update(_tick("09:45:00", 10.0, 10.0))
    assert rt.is_sealed is True
    assert rt.zhaban_count == 1
    assert rt.seal_state == "回封(炸1次)"
