"""端到端往返（唯一新接缝，已经用户确认）：

因子段文件 + 种子化 immutable.db（六表池 + registry + 列配置）
  → Runner 一轮（多模型并行，含一个故障模型）
  → 消费者 UPSERT
  → 看板读侧（panels 列 + 行 model_values）

一条测试钉死全链路契约：帧格式 → UPSERT → columns 排序 → model_values 键值 →
故障模型列沿用缺失语义 + 准入门槛用 admission_output。
"""

import json
import sqlite3
import struct

import pytest

from app.board import _snapshot_common, columns, first_board_auction, sources
from app.persistence.schema import init_immutable_db
from app.runner.multi import MultiRunner
from app.scoring.multi_consumer import ModelScoreWriter
from app.scoring.score_segment_v2 import ScoreReaderV2, create_segment
from app.supervisor import segment_manager

TASK = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
TRADE_DATE = "20261020"

GOOD_MODEL = '''
def load_model(path):
    return Model()

class Model:
    def predict(self, rows, trade_date):
        out = []
        for r in rows:
            strength = float(r.get("limit_up_strength.value") or 0.0)
            out.append({
                "ts_code": r["ts_code"],
                "score": 50.0 + strength * 10.0,
                "seal_prob": 0.9,
            })
        return out
'''

BAD_MODEL = """
def load_model(path):
    return Model()

class Model:
    def predict(self, rows, trade_date):
        raise RuntimeError("injected failure")
"""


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


@pytest.fixture
def env(tmp_path, monkeypatch):
    shm = tmp_path / "shm"
    shm.mkdir()
    monkeypatch.setenv("QSG_SHM_DIR", str(shm))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)
    monkeypatch.setenv("IMMUTABLE_DB", db)
    _snapshot_common.set_st_codes("", [])
    _snapshot_common.reset_admitted_cache()
    return {"db": db, "shm": shm, "tmp": tmp_path}


def _seed_all(env):
    tmp = env["tmp"]
    good_dir = tmp / "models" / "limit_up_v1" / "v1"
    good_dir.mkdir(parents=True)
    (good_dir / "limit_up_v1.py").write_text(GOOD_MODEL, encoding="utf-8")
    bad_dir = tmp / "models" / "stub_bad" / "v1"
    bad_dir.mkdir(parents=True)
    (bad_dir / "stub_bad.py").write_text(BAD_MODEL, encoding="utf-8")

    conn = sqlite3.connect(env["db"])
    # seed 默认指向 service/models 部署目录；测试指到临时模型目录。
    conn.execute(
        "UPDATE model_registry SET expanded_path = ?, entry = 'limit_up_v1:load_model' "
        "WHERE model_id = 'limit_up_v1'",
        (str(good_dir),),
    )
    conn.execute(
        "INSERT INTO model_registry (model_id, model_version, enabled, expanded_path, "
        " entry, updated_at) VALUES ('stub_bad', 'v1', 1, ?, 'stub_bad:load_model', 'x')",
        (str(bad_dir),),
    )
    # 故障模型的列（enabled）：列在、值缺（null）。
    conn.execute(
        "INSERT INTO board_model_column (column_key, model_id, output_name, label, "
        " display_order, format, unit, sortable, enabled) "
        "VALUES ('stub_bad.score', 'stub_bad', 'score', '故障模型', 97, 'float:0', NULL, 1, 1)"
    )
    # 池：600001.SH 有因子，600005.SH 无因子（D23 → 不出分）。
    conn.executemany(
        "INSERT INTO first_board_auction_snapshot "
        "(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, auction_amount) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [
            (TRADE_DATE, "600001.SH", "09:25:00", 10.0, 1e8, 11.0, 10.0, 1e8),
            (TRADE_DATE, "600005.SH", "09:25:00", 9.9, 1e8, 10.9, 9.9, 1e8),
        ],
    )
    conn.commit()
    conn.close()


def test_full_round_trip(env):
    _seed_all(env)
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=16, slot_size=1600
    )
    _write_factor_slot(factor.path, 0, "limit_up_strength", "600001.SH", 3.0)

    score_segment = env["shm"] / "qsg_scores_v2"
    create_segment(score_segment, capacity=128)

    # 1) Runner 一轮：good 出分、bad 故障（互不阻断）。
    runner = MultiRunner(
        immutable_db=env["db"], factor_source=factor.path,
        score_segment=score_segment, models_root=env["tmp"] / "models",
        registry_refresh_s=0.0,
    )
    report = runner.run_round()
    runner.close()
    assert report.models_ok == 1
    assert report.models_failed == 1
    assert report.input_rows == 1  # 池 2 只，因子只覆盖 1 只

    # 2) 消费者落库。
    with ScoreReaderV2(score_segment) as reader:
        frames = reader.poll()
    written = ModelScoreWriter(env["db"]).upsert_frames(frames)
    assert written == 2  # score + seal_prob（故障模型 0 行）

    conn = sqlite3.connect(env["db"])
    rows = conn.execute(
        "SELECT model_id, output_name, value FROM model_score_latest "
        "WHERE trade_date = ? ORDER BY model_id, output_name",
        (TRADE_DATE,),
    ).fetchall()
    conn.close()
    assert rows == [
        ("limit_up_v1", "score", 80.0),        # 50 + 3.0×10
        ("limit_up_v1", "seal_prob", 0.9),
    ]

    # 3) 看板读侧：columns 全量序 + 行 model_values + 准入门槛。
    with sources.read_scope():
        merged_columns = columns.panels_columns()
        board_rows = first_board_auction.build_rows(TRADE_DATE)

    keys = [column["key"] for column in merged_columns]
    assert keys == [
        "time", "code", "name", "price", "pct_chg", "auction_pct",
        "auction_amount", "amount", "float_mv",
        "limit_up_v1.score", "limit_up_v1.seal_prob", "stub_bad.score",
        "topics", "content",
    ]
    model_cols = {c["key"]: c for c in merged_columns if not c["base"]}
    assert model_cols["limit_up_v1.score"]["format"] == "float:0"
    assert model_cols["limit_up_v1.seal_prob"]["format"] == "prob"
    assert all("format" not in c for c in merged_columns if c["base"])

    # 准入：600001 seal_prob=0.9 ≥ 0.75 → 展示；600005 无因子无分 → 隐藏。
    assert [row["row_id"] for row in board_rows] == ["600001.SH"]
    row = board_rows[0]
    # D26：model_values 只含有输出的键（stub_bad 列在 columns 里、值缺）。
    assert row["model_values"] == {
        "limit_up_v1.score": 80.0,
        "limit_up_v1.seal_prob": 0.9,
    }
    # 兼容键继续可读（旧 drawer/测试）。
    assert row["score"] == 80.0
    assert row["seal_prob"] == 0.9

    # 4) 故障模型恢复后：下一轮出分 → 列出现值（沿用语义闭环）。
    conn = sqlite3.connect(env["db"])
    conn.execute("DELETE FROM model_registry WHERE model_id = 'stub_bad'")
    conn.execute(
        "INSERT INTO model_registry (model_id, model_version, enabled, expanded_path, "
        " entry, updated_at) VALUES ('stub_bad', 'v1', 1, ?, "
        " 'limit_up_v1:load_model', 'x')",
        (str(env["tmp"] / "models" / "limit_up_v1" / "v1"),),
    )
    conn.commit()
    conn.close()
    score_segment2 = env["shm"] / "qsg_scores_v2"
    runner2 = MultiRunner(
        immutable_db=env["db"], factor_source=factor.path,
        score_segment=score_segment2, models_root=env["tmp"] / "models",
        registry_refresh_s=0.0,
    )
    report2 = runner2.run_round()
    runner2.close()
    assert report2.models_ok == 2
    with ScoreReaderV2(score_segment2) as reader:
        frames2 = reader.poll()
    assert {f.model_id for f in frames2} == {"limit_up_v1", "stub_bad"}
