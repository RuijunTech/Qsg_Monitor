"""Qlib 多模型端到端（MultiRunner 隔离）：不同因子/相同因子/缺因子只失败自己。

qlib 未安装 → 通过 app.models._qlib_hooks 打桩（该模块不受 ModelAdapter 重导影响）。
"""

import json
import sqlite3
import struct

import pytest

from app.models import _qlib_hooks
from app.persistence.schema import init_immutable_db
from app.runner.multi import MultiRunner
from app.scoring.score_segment_v2 import ScoreReaderV2, create_segment
from app.supervisor import segment_manager

TRADE_DATE = "20261021"
TASK = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
ENTRY = "app.models.qlib_pipeline:load_model"


class FakeModel:
    def __init__(self, value):
        self.value = value

    def predict(self, dataset, segment="all"):
        df = dataset.prepare(segment)
        return [self.value] * len(df)


@pytest.fixture
def env(tmp_path, monkeypatch):
    shm = tmp_path / "shm"
    shm.mkdir()
    monkeypatch.setenv("QSG_SHM_DIR", str(shm))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)

    models = {}

    def fake_load(path):
        # path = <models_root>/<model_id>/<version>/model/model.pkl
        model_id = path.parent.parent.parent.name
        return FakeModel(models[model_id])

    monkeypatch.setattr(_qlib_hooks, "load_pickle", fake_load)
    return {"db": db, "shm": shm, "tmp": tmp_path, "models": models}


def _bundle(env, model_id, fields):
    d = env["tmp"] / "models" / model_id / "v1" / "model"
    d.mkdir(parents=True, exist_ok=True)
    lines = ["stages:", "  factors:", "    - fields:"]
    lines += [f'        - "${f}"' for f in fields]
    (d / "pipeline.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (d / "model.pkl").write_bytes(b"stub")
    return env["tmp"] / "models" / model_id / "v1"


def _registry(env, rows):
    conn = sqlite3.connect(env["db"])
    conn.execute("DELETE FROM model_registry")
    conn.executemany(
        "INSERT INTO model_registry (model_id, model_version, enabled, display_name, "
        " admission_output, expanded_path, entry, input_factors, timeout_s, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(r["model_id"], "v1", 1, None, None, str(r["expanded"]), ENTRY,
          json.dumps(r.get("input_factors", [])), 4.0, "2026-10-21") for r in rows],
    )
    conn.commit()
    conn.close()


def _seed_pool(env, codes):
    conn = sqlite3.connect(env["db"])
    conn.executemany(
        "INSERT INTO first_board_auction_snapshot "
        "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [(TRADE_DATE, c, "10:00:00", 10.0, 1e7, 11.0, 10.0, 1e7) for c in codes],
    )
    conn.commit()
    conn.close()


def _write_slot(path, index, signal, symbol, value, *, slot_size=1600):
    payload = {
        "name": signal, "symbol": symbol,
        "ts_event": 1_700_000_000_000_000_000, "ts": 1_700_000_000_000_000_000,
        "signal_type": "TimeSeries", "values": [["value", value]],
    }
    key = f"{signal}\x00{symbol}".encode()
    body = json.dumps(payload).encode()
    with path.open("r+b") as fh:
        fh.seek(16 + index * slot_size)
        fh.write(struct.pack("<Q", 2))
        fh.write(bytes([len(key)]))
        fh.write(struct.pack("<I", len(body)))
        fh.write(b"\x00" * 3)
        fh.write(key.ljust(64, b"\x00"))
        fh.write(body)


def _factor_segment(env, slots):
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=32, slot_size=1600,
    )
    for i, (signal, symbol, value) in enumerate(slots):
        _write_slot(factor.path, i, signal, symbol, value)
    return factor.path


def _runner(env, factor):
    seg = env["shm"] / "qsg_scores_v2"
    create_segment(seg, capacity=256)
    return MultiRunner(
        immutable_db=env["db"], factor_source=factor, score_segment=seg,
        models_root=env["tmp"] / "models", registry_refresh_s=0.0,
    )


def _frames(env):
    with ScoreReaderV2(env["shm"] / "qsg_scores_v2") as reader:
        return reader.poll()


def test_two_models_with_different_factors_are_isolated(env):
    a = _bundle(env, "qlib_a", ["limit_up_time"])
    b = _bundle(env, "qlib_b", ["limit_up_amount"])
    env["models"].update({"qlib_a": 1.5, "qlib_b": -0.3})
    _registry(env, [
        {"model_id": "qlib_a", "expanded": a, "input_factors": ["limit_up_time"]},
        {"model_id": "qlib_b", "expanded": b, "input_factors": ["limit_up_amount"]},
    ])
    _seed_pool(env, ["600001.SH", "600002.SH"])
    factor = _factor_segment(env, [
        ("limit_up_time", "600001.SH", 1.0), ("limit_up_time", "600002.SH", 2.0),
        ("limit_up_amount", "600001.SH", 3.0), ("limit_up_amount", "600002.SH", 4.0),
    ])
    runner = _runner(env, factor)
    report = runner.run_round()
    runner.close()

    assert report.models_ok == 2 and report.models_failed == 0
    got = {(f.model_id, f.ts_code): dict(f.outputs)["score"] for f in _frames(env)}
    assert got == {
        ("qlib_a", "600001.SH"): 1.5, ("qlib_a", "600002.SH"): 1.5,
        ("qlib_b", "600001.SH"): -0.3, ("qlib_b", "600002.SH"): -0.3,
    }


def test_missing_factor_only_fails_that_model(env):
    ok = _bundle(env, "qlib_ok", ["limit_up_time"])
    bad = _bundle(env, "qlib_bad", ["nonexistent_factor"])
    env["models"].update({"qlib_ok": 2.0, "qlib_bad": 9.9})
    _registry(env, [
        {"model_id": "qlib_ok", "expanded": ok, "input_factors": ["limit_up_time"]},
        {"model_id": "qlib_bad", "expanded": bad, "input_factors": ["nonexistent_factor"]},
    ])
    _seed_pool(env, ["600001.SH"])
    factor = _factor_segment(env, [("limit_up_time", "600001.SH", 1.0)])
    runner = _runner(env, factor)
    report = runner.run_round()
    runner.close()

    assert report.models_ok == 1 and report.models_failed == 1
    assert {f.model_id for f in _frames(env)} == {"qlib_ok"}  # 失败模型不产生伪结果


def test_same_factors_two_models_still_independent(env):
    a = _bundle(env, "qlib_a", ["limit_up_time"])
    b = _bundle(env, "qlib_b", ["limit_up_time"])
    env["models"].update({"qlib_a": 0.1, "qlib_b": 0.2})
    _registry(env, [
        {"model_id": "qlib_a", "expanded": a, "input_factors": ["limit_up_time"]},
        {"model_id": "qlib_b", "expanded": b, "input_factors": ["limit_up_time"]},
    ])
    _seed_pool(env, ["600001.SH"])
    factor = _factor_segment(env, [("limit_up_time", "600001.SH", 1.0)])
    runner = _runner(env, factor)
    report = runner.run_round()
    runner.close()

    assert report.models_ok == 2
    got = {f.model_id: dict(f.outputs)["score"] for f in _frames(env)}
    assert got == {"qlib_a": 0.1, "qlib_b": 0.2}


def test_excluded_models_do_not_run(env):
    """Q3=a：close 链路排除因子不可覆盖的模型——不跑、不算失败、不写帧。"""
    a = _bundle(env, "qlib_a", ["limit_up_time"])
    b = _bundle(env, "qlib_b", ["nonexistent_factor"])
    env["models"].update({"qlib_a": 0.5, "qlib_b": 9.9})
    _registry(env, [
        {"model_id": "qlib_a", "expanded": a, "input_factors": ["limit_up_time"]},
        {"model_id": "qlib_b", "expanded": b, "input_factors": ["nonexistent_factor"]},
    ])
    _seed_pool(env, ["600001.SH"])
    factor = _factor_segment(env, [("limit_up_time", "600001.SH", 1.0)])
    runner = _runner(env, factor)
    runner.exclude_models = {"qlib_b"}
    report = runner.run_round()
    runner.close()

    assert report.models_ok == 1 and report.models_failed == 0
    assert {f.model_id for f in _frames(env)} == {"qlib_a"}
