"""multi-model Runner 单轮语义（§4）：池∩因子、失败隔离、软超时、输出上限、registry 守护。"""

import json
import sqlite3
import struct
import time

import pytest

from app.persistence.schema import init_immutable_db
from app.runner.multi import MultiRunner, load_admission_output, load_pool
from app.scoring import multi_contracts as mc
from app.scoring.score_segment_v2 import ScoreReaderV2, create_segment
from app.supervisor import segment_manager

TASK = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
TRADE_DATE = "20261020"


@pytest.fixture
def env(tmp_path, monkeypatch):
    shm = tmp_path / "shm"
    shm.mkdir()
    monkeypatch.setenv("QSG_SHM_DIR", str(shm))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))
    # Runner 会读 signal_ingest 写的交易日提示；测试默认指向不存在的临时文件，
    # 避免使用宿主机 /dev/shm 里的真实日期。
    monkeypatch.setenv("QSG_TRADE_DATE_FILE", str(tmp_path / "qsg_trade_date"))
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)
    return {"db": db, "shm": shm, "tmp": tmp_path}


def _registry_set(db: str, rows: list[dict]) -> None:
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM model_registry")
    conn.executemany(
        "INSERT INTO model_registry (model_id, model_version, enabled, display_name, "
        " admission_output, expanded_path, entry, input_factors, timeout_s, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (r["model_id"], r.get("model_version", "v1"), 1, None, r.get("admission_output"),
             r["expanded_path"], r["entry"], None, r.get("timeout_s"), "2026-10-20")
            for r in rows
        ],
    )
    conn.commit()
    conn.close()


def _seed_pool(db: str, table: str, codes: list[str], trade_date: str = TRADE_DATE) -> None:
    conn = sqlite3.connect(db)
    conn.executemany(
        f"INSERT INTO {table} "
        "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [(trade_date, c, "10:00:00", 10.0, 1e7, 11.0, 10.0, 1e7) for c in codes],
    )
    conn.commit()
    conn.close()


def _write_factor_slot(path, index, signal, symbol, values, *, slot_size=1600, ver=2):
    payload = {
        "name": signal, "symbol": symbol,
        "ts_event": 1_700_000_000_000_000_000, "ts": 1_700_000_000_000_000_000,
        "signal_type": "TimeSeries", "values": [["value", values]],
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


def _write_model(tmp, name: str, code: str) -> str:
    d = tmp / "models" / name / "v1"
    d.mkdir(parents=True)
    (d / f"{name}.py").write_text(code, encoding="utf-8")
    return str(d)


GOOD_MODEL = """
def load_model(path):
    return Model()

class Model:
    def predict(self, rows, trade_date):
        return [
            {"ts_code": r["ts_code"], "score": 10.0, "seal_prob": 0.9, "rank": 1}
            for r in rows
        ]
"""

BAD_MODEL = """
def load_model(path):
    return Model()

class Model:
    def predict(self, rows, trade_date):
        raise RuntimeError("boom")
"""

SLOW_MODEL = """
import time as _t

def load_model(path):
    return Model()

class Model:
    def predict(self, rows, trade_date):
        _t.sleep(0.5)
        return [{"ts_code": r["ts_code"], "score": 1.0} for r in rows]
"""

TOO_MANY_OUTPUTS = """
def load_model(path):
    return Model()

class Model:
    def predict(self, rows, trade_date):
        return [
            {"ts_code": r["ts_code"], **{f"f{i}": float(i) for i in range(9)}}
            for r in rows
        ]
"""


def _make_runner(env, factor) -> MultiRunner:
    seg = env["shm"] / "qsg_scores_v2"
    create_segment(seg, capacity=128)
    return MultiRunner(
        immutable_db=env["db"], factor_source=factor, score_segment=seg,
        models_root=env["tmp"] / "models",
        registry_refresh_s=0.0,  # 每轮都刷新（测试注入变更）
    )


def _factor(env, slots):
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=16, slot_size=1600
    )
    for i, (signal, symbol, value) in enumerate(slots):
        _write_factor_slot(factor.path, i, signal, symbol, value)
    return factor.path


def _seeded_env(env, model_code=GOOD_MODEL, model_id="stub_a", pool_codes=("600001.SH",),
                with_factors=("600001.SH",), admission=None, extra_rows=()):
    good = _write_model(env["tmp"], model_id, model_code)
    rows = [{"model_id": model_id, "expanded_path": good,
             "entry": f"{model_id}:load_model",
             **({"admission_output": admission} if admission else {})}]
    rows.extend(extra_rows)
    _registry_set(env["db"], rows)
    _seed_pool(env["db"], "first_board_auction_snapshot", list(pool_codes))
    factor = _factor(
        env,
        [("limit_up_strength", code, 3.0) for code in with_factors],
    )
    return factor


def test_input_rows_are_pool_intersect_factor_coverage(env):
    """D23：无因子标的不进输入行、不写帧。"""
    factor = _seeded_env(env, pool_codes=["600001.SH", "600005.SH"],
                         with_factors=["600001.SH"])
    runner = _make_runner(env, factor)
    report = runner.run_round()
    runner.close()
    assert report.pool_size == 2
    assert report.input_rows == 1
    with ScoreReaderV2(env["shm"] / "qsg_scores_v2") as reader:
        frames = reader.poll()
    assert [f.ts_code for f in frames] == ["600001.SH"]
    assert dict(frames[0].outputs)["seal_prob"] == 0.9


def test_single_model_failure_does_not_block_others(env):
    """D7：故障模型只降级自己，其他模型照常出分。"""
    good = _write_model(env["tmp"], "stub_a", GOOD_MODEL)
    bad = _write_model(env["tmp"], "stub_b", BAD_MODEL)
    _registry_set(env["db"], [
        {"model_id": "stub_a", "expanded_path": good, "entry": "stub_a:load_model"},
        {"model_id": "stub_b", "expanded_path": bad, "entry": "stub_b:load_model"},
    ])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    factor = _factor(env, [("limit_up_strength", "600001.SH", 3.0)])
    runner = _make_runner(env, factor)
    report = runner.run_round()
    runner.close()
    assert report.models_ok == 1
    assert report.models_failed == 1
    with ScoreReaderV2(env["shm"] / "qsg_scores_v2") as reader:
        frames = reader.poll()
    assert {f.model_id for f in frames} == {"stub_a"}


def test_soft_timeout_discards_result(env):
    """D7/D15：软超时弃结果（该模型当轮无输出），不拖累整轮。"""
    slow = _write_model(env["tmp"], "stub_slow", SLOW_MODEL)
    _registry_set(env["db"], [
        {"model_id": "stub_slow", "expanded_path": slow,
         "entry": "stub_slow:load_model", "timeout_s": 0.05},
    ])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    factor = _factor(env, [("limit_up_strength", "600001.SH", 3.0)])
    runner = _make_runner(env, factor)
    report = runner.run_round()
    runner.close()
    assert report.models_ok == 0
    assert report.models_failed == 1
    assert any("timeout" in e for e in report.errors)
    with ScoreReaderV2(env["shm"] / "qsg_scores_v2") as reader:
        assert reader.poll() == []


def test_soft_timeout_releases_inflight_after_thread_finishes(env):
    """软超时后线程真正结束必须释放 inflight，否则该模型永久跳过。"""
    slow = _write_model(env["tmp"], "stub_slow", SLOW_MODEL)
    _registry_set(env["db"], [
        {"model_id": "stub_slow", "expanded_path": slow,
         "entry": "stub_slow:load_model", "timeout_s": 0.05},
    ])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    factor = _factor(env, [("limit_up_strength", "600001.SH", 3.0)])
    runner = _make_runner(env, factor)
    assert runner.run_round().models_ok == 0   # 0.05s 超时，线程继续跑
    time.sleep(0.7)                            # 等慢模型线程结束（sleep 0.5s）
    assert "stub_slow" not in runner._inflight  # 回调已释放，不再永久跳过
    assert any("timeout" in e for e in runner.run_round().errors)
    runner.close()


def test_trade_date_hint_reads_signal_ingest_file(env, monkeypatch, tmp_path):
    """Runner 用 signal_ingest 写的当日提示，而不是池表 MAX(date)（池可能为空）。"""
    from app.runner.multi import _trade_date_hint

    hint = tmp_path / "qsg_trade_date"
    hint.write_text("20261018", encoding="utf-8")
    monkeypatch.setenv("QSG_TRADE_DATE_FILE", str(hint))
    assert _trade_date_hint() == "20261018"

    hint.write_text("bad", encoding="utf-8")
    assert _trade_date_hint() is None


def test_output_count_over_limit_rejects_model(env):
    """D25：每模型输出 ≤8；超限该模型当轮整体作废。"""
    fat = _write_model(env["tmp"], "stub_fat", TOO_MANY_OUTPUTS)
    _registry_set(env["db"], [
        {"model_id": "stub_fat", "expanded_path": fat, "entry": "stub_fat:load_model"},
    ])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    factor = _factor(env, [("limit_up_strength", "600001.SH", 3.0)])
    runner = _make_runner(env, factor)
    report = runner.run_round()
    runner.close()
    assert report.models_ok == 0
    with ScoreReaderV2(env["shm"] / "qsg_scores_v2") as reader:
        assert reader.poll() == []


def test_empty_pool_scores_nothing(env):
    """池为空 → 不出分；打分范围只取快照表当日池。"""
    factor = _seeded_env(env, pool_codes=[], with_factors=["600001.SH"])
    runner = _make_runner(env, factor)
    report = runner.run_round()
    runner.close()
    assert report.pool_size == 0
    assert report.input_rows == 0
    assert report.errors == []
    with ScoreReaderV2(env["shm"] / "qsg_scores_v2") as reader:
        assert reader.poll() == []


def test_admission_model_disable_is_refused(env):
    """D24：停用 admission_output 来源模型 → 拒绝生效。"""
    good = _write_model(env["tmp"], "stub_a", GOOD_MODEL)
    _registry_set(env["db"], [
        {"model_id": "stub_a", "expanded_path": good, "entry": "stub_a:load_model",
         "admission_output": "stub_a.seal_prob"},
    ])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    factor = _factor(env, [("limit_up_strength", "600001.SH", 3.0)])
    runner = _make_runner(env, factor)
    runner.run_round()

    conn = sqlite3.connect(env["db"])
    conn.execute("UPDATE model_registry SET enabled = 0 WHERE model_id = 'stub_a'")
    conn.commit()
    conn.close()
    runner.run_round()  # 刷新 registry：应拒绝停用
    conn = sqlite3.connect(env["db"])
    enabled = conn.execute(
        "SELECT enabled FROM model_registry WHERE model_id='stub_a'"
    ).fetchone()[0]
    conn.close()
    assert enabled == 0  # DB 是运维写的，Runner 不改库；但内存里模型保留
    with ScoreReaderV2(env["shm"] / "qsg_scores_v2") as reader:
        reader.poll()  # 清水位
    report = runner.run_round()
    runner.close()
    assert report.models_ok == 1  # 仍在运行（拒绝停用）


def test_intraday_version_change_is_refused(env):
    """D16：盘中 model_version 变更不生效（沿用旧版本规格）。"""
    good = _write_model(env["tmp"], "stub_a", GOOD_MODEL)
    _registry_set(env["db"], [
        {"model_id": "stub_a", "model_version": "v1", "expanded_path": good,
         "entry": "stub_a:load_model"},
    ])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    factor = _factor(env, [("limit_up_strength", "600001.SH", 3.0)])
    runner = _make_runner(env, factor)
    runner.run_round()

    conn = sqlite3.connect(env["db"])
    conn.execute("UPDATE model_registry SET model_version='v2' WHERE model_id='stub_a'")
    conn.commit()
    conn.close()
    runner.run_round()
    with ScoreReaderV2(env["shm"] / "qsg_scores_v2") as reader:
        reader.poll()
    report = runner.run_round()
    runner.close()
    assert report.models_ok == 1  # 旧 adapter 继续跑
    with ScoreReaderV2(env["shm"] / "qsg_scores_v2") as reader:
        frames = reader.poll()
    assert all(f.model_version == "v1" for f in frames)  # 帧里仍是 v1


def test_new_model_takes_effect_next_round(env):
    """D16：新增模型下一轮生效。"""
    good = _write_model(env["tmp"], "stub_a", GOOD_MODEL)
    other = _write_model(env["tmp"], "stub_b", GOOD_MODEL)
    _registry_set(env["db"], [
        {"model_id": "stub_a", "expanded_path": good, "entry": "stub_a:load_model"},
    ])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    factor = _factor(env, [("limit_up_strength", "600001.SH", 3.0)])
    runner = _make_runner(env, factor)
    runner.run_round()
    with ScoreReaderV2(env["shm"] / "qsg_scores_v2") as reader:
        reader.poll()

    conn = sqlite3.connect(env["db"])
    conn.execute(
        "INSERT INTO model_registry (model_id, model_version, enabled, expanded_path, "
        " entry, updated_at) VALUES ('stub_b','v1',1,?,'stub_b:load_model','x')",
        (other,),
    )
    conn.commit()
    conn.close()
    report = runner.run_round()
    runner.close()
    assert report.models_ok == 2


def test_load_pool_unions_all_six_tables(env):
    """D8：池 = 六表并集；trade_date 取池表内最大日期。"""
    for index, table in enumerate(mc.BOARD_POOL_TABLES[:3]):
        _seed_pool(env["db"], table, [f"60000{index}1.SH"], trade_date="20261019")
    _seed_pool(env["db"], mc.BOARD_POOL_TABLES[3], ["699999.SH"])
    conn = sqlite3.connect(f"file:{env['db']}?mode=ro", uri=True)
    trade_date, codes = load_pool(conn)
    conn.close()
    assert trade_date == "20261020"
    assert "699999.SH" in codes


def test_load_pool_pins_codes_to_max_trade_date(env):
    """issue #58：历史日期上过板的票不得混入当日池（截面 rank 的宇宙必须是当日）。"""
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"], trade_date="20261018")
    _seed_pool(env["db"], "consecutive_intraday_snapshot", ["600002.SH"], trade_date=TRADE_DATE)
    conn = sqlite3.connect(f"file:{env['db']}?mode=ro", uri=True)
    trade_date, codes = load_pool(conn)
    conn.close()
    assert trade_date == TRADE_DATE
    assert codes == {"600002.SH"}


def test_load_pool_for_date_returns_only_requested_date(env):
    """issue #58：日终链路按指定交易日取池，不取 max（跨零点重跑也固定）。"""
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"], trade_date="20261018")
    _seed_pool(env["db"], "consecutive_intraday_snapshot", ["600002.SH"], trade_date=TRADE_DATE)
    conn = sqlite3.connect(f"file:{env['db']}?mode=ro", uri=True)
    from app.runner.multi import load_pool_for_date
    assert load_pool_for_date(conn, "20261018") == {"600001.SH"}
    assert load_pool_for_date(conn, TRADE_DATE) == {"600002.SH"}
    assert load_pool_for_date(conn, "20261001") == set()
    conn.close()


def test_consecutive_empty_rounds_alarm_counter(env, caplog):
    """D5/§7：池非空但连续无输出 → 计数递增并打 ERROR。"""
    bad = _write_model(env["tmp"], "stub_b", BAD_MODEL)
    _registry_set(env["db"], [
        {"model_id": "stub_b", "expanded_path": bad, "entry": "stub_b:load_model"},
    ])
    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"])
    factor = _factor(env, [("limit_up_strength", "600001.SH", 3.0)])
    runner = _make_runner(env, factor)
    runner.empty_alarm_rounds = 2
    with caplog.at_level("ERROR", logger="qsg.runner.multi"):
        runner.run_round()
        runner.run_round()
    runner.close()
    assert runner.status()["rounds_without_output"] == 2
    assert any("连续" in r.message for r in caplog.records)


def test_run_round_with_pinned_trade_date(env):
    """issue #58：pool_trade_date 固定打分日——只取该日池，帧 trade_date 也固定。"""
    from app.runner.multi import MultiRunner as _MR

    _seed_pool(env["db"], "first_board_auction_snapshot", ["600001.SH"], trade_date="20261018")
    _seed_pool(env["db"], "consecutive_intraday_snapshot", ["600002.SH"], trade_date=TRADE_DATE)
    # 因子覆盖两天都在池里的票
    factor = _factor(env, [
        ("limit_up_strength", "600001.SH", 3.0),
        ("limit_up_strength", "600002.SH", 4.0),
    ])
    good = _write_model(env["tmp"], "stub_a", GOOD_MODEL)
    _registry_set(env["db"], [
        {"model_id": "stub_a", "expanded_path": good, "entry": "stub_a:load_model"},
    ])
    seg = env["shm"] / "qsg_scores_pinned"
    create_segment(seg, capacity=128)
    runner = _MR(
        immutable_db=env["db"], factor_source=factor, score_segment=seg,
        models_root=env["tmp"] / "models", registry_refresh_s=0.0,
        pool_trade_date="20261018",
    )
    report = runner.run_round()
    runner.close()
    assert report.trade_date == "20261018"
    assert report.pool_size == 1  # 池只取 20261018
    with ScoreReaderV2(seg) as reader:
        frames = reader.poll()
    # 打分范围 = 该日池 ∩ 因子覆盖集：池外的 600002 即使有因子也不出分
    assert [f.ts_code for f in frames] == ["600001.SH"]
    assert all(f.trade_date == 20261018 for f in frames)
