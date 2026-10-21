"""close_main 编排接缝（issue #58 唯一新接缝）：门控、退出码、落表、清理。"""

import json
import sqlite3
import struct
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.persistence.schema import init_immutable_db
from app.runner.close_main import (
    RC_CONFIG,
    RC_EMPTY_POOL,
    RC_INCOMPLETE,
    RC_OK,
    RC_SCORING,
    CloseDeps,
    FactorPhase,
    run_close,
)
from app.scoring.contracts import FACTOR_NAMES
from app.supervisor import segment_manager

CST = ZoneInfo("Asia/Shanghai")
TRADE_DATE = "20261020"
TASK = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

GOOD_MODEL = """
def load_model(path):
    return Model()

class Model:
    def predict(self, rows, trade_date):
        return [{"ts_code": r["ts_code"], "score": 10.0, "seal_prob": 0.9} for r in rows]
"""

BAD_MODEL = """
def load_model(path):
    return Model()

class Model:
    def predict(self, rows, trade_date):
        raise RuntimeError("boom")
"""


def _write_factor_slot(path, index, signal, symbol, value, *, slot_size=1600, ver=2):
    payload = {
        "name": signal, "symbol": symbol,
        "ts_event": 1_700_000_000_000_000_000, "ts": 1_700_000_000_000_000_000,
        "signal_type": "TimeSeries", "values": [["value", value]],
    }
    key = f"{signal}\x00{symbol}".encode()
    body = json.dumps(payload).encode()
    with path.open("r+b") as fh:
        fh.seek(16 + index * slot_size)
        fh.write(struct.pack("<Q", ver))
        fh.write(bytes([len(key)]))
        fh.write(struct.pack("<I", len(body)))
        fh.write(b"\x00" * 3)
        fh.write(key.ljust(64, b"\x00"))
        fh.write(body)


@pytest.fixture
def env(tmp_path, monkeypatch):
    shm = tmp_path / "shm"
    shm.mkdir()
    monkeypatch.setenv("QSG_SHM_DIR", str(shm))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)

    factor_dir = tmp_path / "factors-close"
    factor_dir.mkdir()
    (factor_dir / "factor-manifest.json").write_text(json.dumps({
        "schema": "qsg.factor-manifest", "version": 1,
        "factor_release_id": "11111111-1111-4111-8111-111111111111", "factor_schema_version": 4, "abi_version": 1,
        "factors": [{"name": n, "file": f"lib{n}_signal.so", "sha256": "a" * 64,
                     "abi_version": 1} for n in FACTOR_NAMES],
    }), encoding="utf-8")

    status_dir = tmp_path / "status"
    deps = CloseDeps(
        immutable_db=Path(db),
        factor_dir=factor_dir,
        factor_flink=shm / "close_factor.flink",   # 由 fake spawn 覆写为真实段 flink
        factor_shm_name="qsg_factors_close_test",
        score_segment=shm / "qsg_scores_close_test",
        models_root=tmp_path / "models",
        status_dir=status_dir,
        signal_live_bin="/bin/true",
        capacity=128,
        now=lambda: datetime(2026, 10, 20, 16, 0, tzinfo=CST),
    )
    return {"db": db, "shm": shm, "tmp": tmp_path, "deps": deps, "status": status_dir,
            "monkeypatch": monkeypatch}


def _registry_set(db, rows):
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM model_registry")
    conn.executemany(
        "INSERT INTO model_registry (model_id, model_version, enabled, display_name, "
        " admission_output, expanded_path, entry, input_factors, timeout_s, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [(r["model_id"], "v1", 1, None, None, r["expanded_path"], r["entry"],
          json.dumps(r["input_factors"]) if r.get("input_factors") else None, None,
          "2026-10-20") for r in rows],
    )
    conn.commit()
    conn.close()


def _seed_pool(db, table, codes, trade_date=TRADE_DATE):
    conn = sqlite3.connect(db)
    conn.executemany(
        f"INSERT INTO {table} "
        "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [(trade_date, c, "10:00:00", 10.0, 1e7, 11.0, 10.0, 1e7) for c in codes],
    )
    conn.commit()
    conn.close()


def _write_model(tmp, name, code):
    d = tmp / "models" / name / "v1"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{name}.py").write_text(code, encoding="utf-8")
    return str(d)


def _close_rows(db):
    conn = sqlite3.connect(db)
    try:
        return sorted(conn.execute(
            "SELECT trade_date, ts_code, model_id, output_name, value FROM model_score_close"
        ).fetchall())
    finally:
        conn.close()


def _spawn_ok(env, slots):
    """fake 因子阶段：每次调用都重建段写槽（真实回放每次都重建段），marker saw_close=true。"""

    def spawn():
        factor = segment_manager.create_factor_segment(
            role="candidate", task_id=TASK, slot_count=16, slot_size=1600,
        )
        for i, (signal, symbol, value) in enumerate(slots):
            _write_factor_slot(factor.path, i, signal, symbol, value)
        env["deps"].factor_flink = factor.path
        return FactorPhase(rc=0, marker={"saw_close": True, "date": TRADE_DATE})
    return spawn


def test_happy_path_writes_close_table(env):
    good = _write_model(env["tmp"], "stub_a", GOOD_MODEL)
    _registry_set(env["db"], [{"model_id": "stub_a", "expanded_path": good,
                               "entry": "stub_a:load_model"}])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH", "600009.SH"])
    env["deps"].spawn_factor = _spawn_ok(env, [("limit_up_strength", "600001.SH", 3.0)])

    assert run_close(TRADE_DATE, env["deps"]) == RC_OK
    rows = _close_rows(env["db"])
    assert rows == [
        ("20261020", "600001.SH", "stub_a", "score", 10.0),
        ("20261020", "600001.SH", "stub_a", "seal_prob", 0.9),
    ]  # 池里有但无因子覆盖的 600009 不出分（D23）
    status = json.loads((env["status"] / f"close_{TRADE_DATE}.json").read_text())
    assert status["rc"] == RC_OK
    assert status["release_id"] == "11111111-1111-4111-8111-111111111111"
    assert status["task_id"] == f"close_{TRADE_DATE}"
    assert status["pool_size"] == 2 and status["input_rows"] == 1
    # 成功后清理隔离段
    assert not env["deps"].factor_flink.exists()
    assert not env["deps"].score_segment.exists()


def test_incomplete_no_close_tick_writes_nothing(env):
    good = _write_model(env["tmp"], "stub_a", GOOD_MODEL)
    _registry_set(env["db"], [{"model_id": "stub_a", "expanded_path": good,
                               "entry": "stub_a:load_model"}])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    env["deps"].spawn_factor = _spawn_ok(env, [("limit_up_strength", "600001.SH", 3.0)])
    env["deps"].spawn_factor = lambda: FactorPhase(rc=0, marker={"saw_close": False})

    assert run_close(TRADE_DATE, env["deps"]) == RC_INCOMPLETE
    assert _close_rows(env["db"]) == []


def test_factor_crash_is_incomplete(env):
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    env["deps"].spawn_factor = lambda: FactorPhase(rc=1, marker=None)
    assert run_close(TRADE_DATE, env["deps"]) == RC_INCOMPLETE
    assert _close_rows(env["db"]) == []


def test_manifest_names_mismatch_fails_fast(env):
    manifest = json.loads((env["deps"].factor_dir / "factor-manifest.json").read_text())
    manifest["factors"] = manifest["factors"][:3]
    (env["deps"].factor_dir / "factor-manifest.json").write_text(
        json.dumps(manifest), encoding="utf-8")
    called = []
    env["deps"].spawn_factor = lambda: called.append(1) or FactorPhase(rc=0)
    assert run_close(TRADE_DATE, env["deps"]) == RC_CONFIG
    assert not called  # fail fast：因子进程根本不拉起


def test_segment_name_conflict_with_live_is_rejected(env, monkeypatch):
    env["monkeypatch"].setenv("QSG_SCORES_V2", str(env["deps"].score_segment))
    env["deps"].spawn_factor = lambda: FactorPhase(rc=0)
    assert run_close(TRADE_DATE, env["deps"]) == RC_CONFIG


def test_date_must_be_today(env):
    env["deps"].spawn_factor = lambda: FactorPhase(rc=0)
    assert run_close("20261019", env["deps"]) == RC_CONFIG


def test_empty_pool_is_not_retryable(env):
    good = _write_model(env["tmp"], "stub_a", GOOD_MODEL)
    _registry_set(env["db"], [{"model_id": "stub_a", "expanded_path": good,
                               "entry": "stub_a:load_model"}])
    env["deps"].spawn_factor = _spawn_ok(env, [("limit_up_strength", "600001.SH", 3.0)])
    assert run_close(TRADE_DATE, env["deps"]) == RC_EMPTY_POOL
    assert _close_rows(env["db"]) == []


def test_model_failure_partial_write_then_scoring_rc(env):
    good = _write_model(env["tmp"], "stub_a", GOOD_MODEL)
    bad = _write_model(env["tmp"], "stub_b", BAD_MODEL)
    _registry_set(env["db"], [
        {"model_id": "stub_a", "expanded_path": good, "entry": "stub_a:load_model"},
        {"model_id": "stub_b", "expanded_path": bad, "entry": "stub_b:load_model"},
    ])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    env["deps"].spawn_factor = _spawn_ok(env, [("limit_up_strength", "600001.SH", 3.0)])

    assert run_close(TRADE_DATE, env["deps"]) == RC_SCORING  # 有失败模型 → 重试类
    rows = _close_rows(env["db"])
    assert all(r[2] == "stub_a" for r in rows) and len(rows) == 2  # 成功模型照常落表


def test_close_skips_models_with_uncovered_factors(env):
    """Q3=a：日终因子段缺列的模型跳过（日志一行，不算失败不告警）。"""
    good = _write_model(env["tmp"], "stub_a", GOOD_MODEL)
    other = _write_model(env["tmp"], "stub_b", GOOD_MODEL)
    _registry_set(env["db"], [
        {"model_id": "stub_a", "expanded_path": good, "entry": "stub_a:load_model"},
        {"model_id": "stub_b", "expanded_path": other, "entry": "stub_b:load_model",
         "input_factors": ["nonexistent_factor"]},
    ])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    env["deps"].spawn_factor = _spawn_ok(env, [("limit_up_strength", "600001.SH", 3.0)])

    assert run_close(TRADE_DATE, env["deps"]) == RC_OK
    rows = _close_rows(env["db"])
    assert rows and all(r[2] == "stub_a" for r in rows)  # 只有未被排除的模型落表
    status = json.loads((env["status"] / f"close_{TRADE_DATE}.json").read_text())
    assert status["excluded_models"] == ["stub_b"]
    assert status["models_failed"] == 0  # 跳过不是失败，不触发重试


def test_rerun_same_day_replaces_whole_block(env):
    good = _write_model(env["tmp"], "stub_a", GOOD_MODEL)
    _registry_set(env["db"], [{"model_id": "stub_a", "expanded_path": good,
                               "entry": "stub_a:load_model"}])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    env["deps"].spawn_factor = _spawn_ok(env, [("limit_up_strength", "600001.SH", 3.0)])
    assert run_close(TRADE_DATE, env["deps"]) == RC_OK
    assert run_close(TRADE_DATE, env["deps"]) == RC_OK  # 幂等重跑
    assert len(_close_rows(env["db"])) == 2
