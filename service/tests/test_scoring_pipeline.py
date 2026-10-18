"""Runner 推理管线：因子段 → 模型 → 分数段。"""

import json
import struct

import pytest

from app.runner import config as runner_config
from app.runner.pipeline import InferencePipeline, rows_from_reading
from app.runner.factor_snapshot import FactorSnapshot
from app.scoring import pyz
from app.scoring import segments as score_segments
from app.scoring.contracts import FACTOR_NAMES
from app.supervisor import segment_manager
from fixtures.scoring.build_fixtures import build_score_pyz

REL = "99999999-9999-4999-8999-999999999999"
TASK = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _write_slot(path, index, signal, symbol, values, *, slot_size=1600, ver=2):
    payload = {
        "name": signal,
        "symbol": symbol,
        "ts_event": 1_700_000_000_000_000_000,
        "ts": 1_700_000_000_000_000_000,
        "signal_type": "TimeSeries",
        "values": [["value", values]],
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


def test_rows_from_reading_accepts_signal_data_values(tmp_path):
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=16, slot_size=1600
    )
    _write_slot(factor.path, 0, FACTOR_NAMES[0], "000001.SZ", 0.5)
    _write_slot(factor.path, 1, FACTOR_NAMES[1], "000001.SZ", 123.0)
    with FactorSnapshot(factor.path) as snap:
        reading = snap.read()
    rows = rows_from_reading(reading, trade_date=20261020)
    assert len(rows) == 1
    assert rows[0]["ts_code"] == "000001.SZ"
    assert rows[0][FACTOR_NAMES[0]] == 0.5
    assert rows[0][FACTOR_NAMES[1]] == 123.0
    assert rows[0]["trade_date"] == 20261020


def test_pipeline_writes_score_frames(tmp_path):
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=16, slot_size=1600
    )
    for index, name in enumerate(FACTOR_NAMES):
        _write_slot(factor.path, index, name, "000001.SZ", 0.25)
    score = segment_manager.create_score_segment(
        role="candidate", task_id=TASK, seq=1, release_id=REL
    )
    expanded = pyz.extract_pyz(
        build_score_pyz(tmp_path / "limit_up.pyz", mode="ok"), "a" * 64
    )
    cfg = runner_config.parse_config(
        {
            "task_id": TASK,
            "release_id": REL,
            "role": "candidate",
            "algorithm_path": str(tmp_path / "limit_up.pyz"),
            "expanded_path": str(expanded),
            "factor_shared_memory": factor.name,
            "score_shared_memory": score.name,
            "score_segment_id": score.name,
            "input_schema_version": 4,
            "output_schema_version": 1,
            "log_path": str(tmp_path / "runner.log"),
            "heartbeat_interval_seconds": 1,
            "strategy_id": "limit_up_runner",
            "trade_date": 20261020,
        }
    )
    pipeline = InferencePipeline(cfg)
    result = pipeline.step()
    assert result.ok
    assert [r.ts_code for r in result.rows] == ["000001.SZ"]
    assert pipeline.stats.output_rows == 1

    from app.scoring.score_reader import ScoreSegmentReader

    reader = ScoreSegmentReader(score.path)
    frames = reader.poll().frames
    reader.close()
    assert len(frames) == 1
    frame = frames[0]
    assert frame.ts_code == "000001.SZ"
    assert frame.release_id == REL
    assert frame.strategy_id == "limit_up_runner"
    assert frame.trade_date == 20261020
    # fixture 模型：score=1.0, seal_prob=0.5
    assert frame.score == pytest.approx(1.0, abs=1e-6)
    assert frame.seal_prob == pytest.approx(0.5, abs=1e-6)
    pipeline.close()


def test_rows_from_reading_flattens_signal_fields(tmp_path):
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=16, slot_size=1600
    )
    payload_values = [["value", 1.5], ["amount", 123.0], ["bad", "x"]]
    key = f"limit_up_amount\x00000001.SZ".encode()
    body = json.dumps(
        {"name": "limit_up_amount", "symbol": "000001.SZ", "values": payload_values}
    ).encode()
    with factor.path.open("r+b") as fh:
        fh.seek(16)
        fh.write(struct.pack("<Q", 2))
        fh.write(bytes([len(key)]))
        fh.write(struct.pack("<I", len(body)))
        fh.write(b"\x00" * 3)
        fh.write(key.ljust(64, b"\x00"))
        fh.write(body)
    with FactorSnapshot(factor.path) as snap:
        rows = rows_from_reading(snap.read(), trade_date=20261020)
    assert rows[0]["limit_up_amount"] == 1.5
    assert rows[0]["limit_up_amount.value"] == 1.5
    assert rows[0]["limit_up_amount.amount"] == 123.0
    assert "limit_up_amount.bad" not in rows[0]


def test_model_adopts_raw_columns_from_contract(tmp_path):
    from app.runner.model_runtime import ModelRuntime

    runtime = ModelRuntime(tmp_path)
    runtime._adopt_input_columns(
        {
            "input": {
                "feature_names": [
                    "limit_up_amount.amount",
                    "limit_up_time.value",
                    "x_cancel_to_turnover",
                ]
            }
        }
    )
    assert runtime.columns == ("limit_up_amount.amount", "limit_up_time.value")
