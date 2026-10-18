"""Runner 推理管线：因子段 → 模型 → 分数段。"""

import json
import struct

import pytest

from app.runner import config as runner_config
from app.runner.pipeline import (
    InferencePipeline,
    _ColumnCache,
    columns_from_reading,
    rows_from_reading,
)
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


def test_columns_from_reading_matches_rows(tmp_path):
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=16, slot_size=1600
    )
    _write_slot(factor.path, 0, FACTOR_NAMES[0], "000001.SZ", 0.5)
    _write_slot(factor.path, 1, FACTOR_NAMES[1], "000001.SZ", 123.0)
    _write_slot(factor.path, 2, FACTOR_NAMES[0], "000002.SZ", 0.75)
    with FactorSnapshot(factor.path) as snap:
        reading = snap.read()
    rows = rows_from_reading(reading, trade_date=20261020)
    columns = columns_from_reading(reading, trade_date=20261020)
    assert columns["ts_code"] == ["000001.SZ", "000002.SZ"]
    assert len({len(values) for values in columns.values()}) == 1
    for index, row in enumerate(rows):
        for key, value in row.items():
            assert columns[key][index] == value
    # 000002.SZ 没有第二个因子：该行填 None（与行式“缺键”等价，模型侧按 D1 填 0）
    assert columns[FACTOR_NAMES[1]][1] is None


class _StubModel:
    """只走列式路径的假模型：用来验证“输入未变不重算”。"""

    columns = FACTOR_NAMES

    def __init__(self):
        self.calls = 0
        self.loaded = False

    def load(self):
        self.loaded = True
        return {}

    def score_columns(self, columns_map):
        from app.runner.model_runtime import BatchResult, ScoreRow

        codes = list(columns_map.get("ts_code") or ())
        dates = list(columns_map.get("trade_date") or ())
        self.calls += 1
        return BatchResult(
            [
                ScoreRow(
                    ts_code=code, score=1.0, seal_prob=0.5, trade_date=date
                )
                for code, date in zip(codes, dates)
            ],
            len(codes),
            len(codes),
            0.0,
            0.0,
        )

    def score(self, rows):  # pragma: no cover - 列式路径不应回退
        raise AssertionError("列式路径不应回退到行式打分")

    def close(self):
        pass


class _StubWriter:
    def __init__(self):
        self.batches = []
        self.touches = 0

    def append_many(self, rows):
        self.batches.append(len(rows))
        return []

    def touch(self):
        self.touches += 1

    def rotation_needed(self, ratio=0.8):
        return False

    def close(self):
        pass


def _pipeline_cfg(tmp_path, factor, score):
    return runner_config.parse_config(
        {
            "task_id": TASK,
            "release_id": REL,
            "role": "candidate",
            "algorithm_path": str(tmp_path / "limit_up.pyz"),
            "expanded_path": str(tmp_path / "expanded"),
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


def test_pipeline_skips_inference_when_input_unchanged(tmp_path):
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=16, slot_size=1600
    )
    _write_slot(factor.path, 0, FACTOR_NAMES[0], "000001.SZ", 0.5)
    _write_slot(factor.path, 1, FACTOR_NAMES[1], "000001.SZ", 123.0)
    score = segment_manager.create_score_segment(
        role="candidate", task_id=TASK, seq=1, release_id=REL
    )
    model, writer = _StubModel(), _StubWriter()
    with FactorSnapshot(factor.path) as snap:
        pipeline = InferencePipeline(
            _pipeline_cfg(tmp_path, factor, score),
            factor_snapshot=snap,
            model=model,
            writer=writer,
        )
        first = pipeline.step()
        assert first.ok and model.calls == 1
        assert writer.batches == [1] and writer.touches == 0

        # 输入（因子段 ver 向量）没变：不重算、不重写，只刷新段 mtime
        second = pipeline.step()
        assert second.rows == []
        assert model.calls == 1
        assert writer.batches == [1]
        assert writer.touches == 1
        assert pipeline.stats.skipped_unchanged == 1

        # 宿主更新了一个槽 → 签名变化 → 重新推理并写回
        _write_slot(factor.path, 0, FACTOR_NAMES[0], "000001.SZ", 0.9, ver=4)
        third = pipeline.step()
        assert third.ok and model.calls == 2
        assert writer.batches == [1, 1]
        assert pipeline.stats.skipped_unchanged == 1


def test_rotate_invalidates_signature_cache(tmp_path):
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=16, slot_size=1600
    )
    _write_slot(factor.path, 0, FACTOR_NAMES[0], "000001.SZ", 0.5)
    score = segment_manager.create_score_segment(
        role="candidate", task_id=TASK, seq=1, release_id=REL
    )
    next_score = segment_manager.create_score_segment(
        role="candidate", task_id=TASK, seq=2, release_id=REL
    )
    model, writer = _StubModel(), _StubWriter()
    with FactorSnapshot(factor.path) as snap:
        pipeline = InferencePipeline(
            _pipeline_cfg(tmp_path, factor, score),
            factor_snapshot=snap,
            model=model,
            writer=writer,
        )
        pipeline.step()
        pipeline.step()
        assert model.calls == 1

        pipeline.rotate(next_score.name)
        # 新段是空的：签名缓存失效，下一轮必须重算并写进新段
        assert pipeline._last_signature is None
        pipeline.step()
        assert model.calls == 2
        assert pipeline._last_signature is not None
        pipeline.close()


def _write_fields(path, index, signal, symbol, values, *, slot_size=1600, ver=2):
    body = json.dumps(
        {"name": signal, "symbol": symbol, "values": values}
    ).encode()
    key = f"{signal}\x00{symbol}".encode()
    with path.open("r+b") as fh:
        fh.seek(16 + index * slot_size)
        fh.write(struct.pack("<Q", ver))
        fh.write(bytes([len(key)]))
        fh.write(struct.pack("<I", len(body)))
        fh.write(b"\x00" * 3)
        fh.write(key.ljust(64, b"\x00"))
        fh.write(body)


def _expected_columns(reading, tracked, trade_date):
    """用全量展开（`columns_from_reading`）算出增量缓存应有的样子。"""
    full = columns_from_reading(reading, trade_date=trade_date)
    count = len(full.get("ts_code") or ())
    out = {name: list(full.get(name) or [None] * count) for name in tracked}
    out["ts_code"] = full["ts_code"]
    out["trade_date"] = full["trade_date"]
    return out


def test_column_cache_incremental_matches_full_rebuild(tmp_path):
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=16, slot_size=1600
    )
    a, b, c = "000001.SZ", "000002.SZ", "000003.SZ"
    # a、b 各有两个 signal，c 只有一个（用作“新 symbol 追加一行”）
    _write_fields(factor.path, 0, FACTOR_NAMES[0], a, [["value", 0.5], ["amount", 7.0]])
    _write_slot(factor.path, 1, FACTOR_NAMES[1], a, 1.0)
    _write_slot(factor.path, 2, FACTOR_NAMES[0], b, 2.0)
    _write_slot(factor.path, 3, FACTOR_NAMES[2], b, 3.0)
    tracked = tuple(FACTOR_NAMES)
    with FactorSnapshot(factor.path) as snap:
        cache = _ColumnCache(tracked, 20261020)
        reading = snap.read()
        assert cache.apply(reading) is None  # 冷启动：必须全量重建
        columns = cache.rebuild(reading)
        assert columns == _expected_columns(reading, tracked, 20261020)

        # 1) 改一个已有 key 的值 → 增量
        _write_slot(factor.path, 1, FACTOR_NAMES[1], a, 1.5, ver=4)
        reading = snap.read()
        columns = cache.apply(reading)
        assert columns is not None
        assert columns == _expected_columns(reading, tracked, 20261020)

        # 2) 出现新 symbol → 增量补行
        _write_fields(factor.path, 4, FACTOR_NAMES[0], c, [["value", 3.0], ["amount", 9.0]])
        reading = snap.read()
        columns = cache.apply(reading)
        assert columns is not None
        assert columns["ts_code"] == [a, b, c]

        # 3) 清掉 b 的一个 signal（该行还有别的因子）→ 增量清列
        _write_slot(factor.path, 3, FACTOR_NAMES[2], b, 3.0, ver=0)
        reading = snap.read()
        columns = cache.apply(reading)
        assert columns is not None
        index = {symbol: i for i, symbol in enumerate(columns["ts_code"])}
        assert columns[FACTOR_NAMES[2]][index[b]] is None
        expected = _expected_columns(reading, tracked, 20261020)
        for name in tracked:
            for symbol in expected["ts_code"]:
                assert columns[name][index[symbol]] == expected[name][index[symbol]]

        # 4) 清掉 a 的最后一个 signal（该行不再有任何因子）→ 行必须消失：全量重建
        _write_slot(factor.path, 0, FACTOR_NAMES[0], a, 0.5, ver=0)
        _write_slot(factor.path, 1, FACTOR_NAMES[1], a, 1.5, ver=0)
        reading = snap.read()
        assert cache.apply(reading) is None
        columns = cache.rebuild(reading)
        assert a not in columns["ts_code"]
        assert columns == _expected_columns(reading, tracked, 20261020)


def test_column_cache_falls_back_when_schema_unknown(tmp_path):
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=16, slot_size=1600
    )
    _write_slot(factor.path, 0, FACTOR_NAMES[0], "000001.SZ", 0.5)
    tracked = tuple(FACTOR_NAMES)
    with FactorSnapshot(factor.path) as snap:
        cache = _ColumnCache(tracked, 20261020)
        cache.rebuild(snap.read())  # 这轮没有变更清单 → 什么都没学到
        # 槽被清空，但该 signal 的字段集合从没见过：只能全量重建
        _write_slot(factor.path, 0, FACTOR_NAMES[0], "000001.SZ", 0.5, ver=0)
        assert cache.apply(snap.read()) is None


def test_factor_reading_reports_changed_keys(tmp_path):
    factor = segment_manager.create_factor_segment(
        role="candidate", task_id=TASK, slot_count=16, slot_size=1600
    )
    with FactorSnapshot(factor.path) as snap:
        first = snap.read()
        assert first.stable and first.changed == ()
        _write_slot(factor.path, 0, FACTOR_NAMES[0], "000001.SZ", 0.5)
        second = snap.read()
        assert second.changed == ((FACTOR_NAMES[0], "000001.SZ"),)
        # 没变化 → 空清单（Runner 据此整轮跳过）
        assert snap.read().changed == ()
        # 清空 → 报删除
        _write_slot(factor.path, 0, FACTOR_NAMES[0], "000001.SZ", 0.5, ver=0)
        assert snap.read().changed == ((FACTOR_NAMES[0], "000001.SZ"),)
