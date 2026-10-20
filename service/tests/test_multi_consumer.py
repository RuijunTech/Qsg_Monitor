"""多模型分数消费（D13）：段 v2 → model_score_latest UPSERT + produced_at 新者胜。"""

import sqlite3

import pytest

from app.persistence.schema import init_immutable_db
from app.scoring.multi_consumer import ModelScoreWriter
from app.scoring.score_segment_v2 import (
    ScoreReaderV2,
    ScoreWriterV2,
    create_segment,
)


@pytest.fixture
def db(tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    return path


@pytest.fixture
def segment(tmp_path):
    path = tmp_path / "shm" / "qsg_scores_v2"
    create_segment(path, capacity=64)
    return path


def _frames(seg):
    with ScoreReaderV2(seg) as reader:
        return reader.poll()


def test_upsert_expands_outputs_and_converts_ms_to_seconds(db, segment):
    with ScoreWriterV2(segment) as writer:
        writer.append(
            trade_date=20261020, ts_code="600001.SH", model_id="limit_up_v1",
            model_version="v1",
            outputs=(("score", 82.5), ("seal_prob", 0.91)),
            input_ts=1_000_000, produced_at=2_000_000,
        )
    written = ModelScoreWriter(db).upsert_frames(_frames(segment))
    assert written == 2
    conn = sqlite3.connect(db)
    rows = conn.execute(
        "SELECT model_id, output_name, value, input_ts, produced_at "
        "FROM model_score_latest WHERE trade_date='20261020' AND ts_code='600001.SH' "
        "ORDER BY output_name"
    ).fetchall()
    conn.close()
    assert rows == [
        ("limit_up_v1", "score", 82.5, 1000.0, 2000.0),
        ("limit_up_v1", "seal_prob", 0.91, 1000.0, 2000.0),
    ]


def test_older_produced_at_never_wins(db, segment):
    writer = ScoreWriterV2(segment)
    up = ModelScoreWriter(db)

    writer.append(trade_date=20261020, ts_code="600001.SH", model_id="m",
                  model_version="v1", outputs=(("score", 2.0),),
                  input_ts=0, produced_at=2_000)
    up.upsert_frames(_frames(segment))

    # 乱序/回放旧帧（produced_at 更小）：拒绝回退。
    writer.append(trade_date=20261020, ts_code="600001.SH", model_id="m",
                  model_version="v1", outputs=(("score", 1.0),),
                  input_ts=0, produced_at=1_000)
    up.upsert_frames(_frames(segment))
    conn = sqlite3.connect(db)
    value = conn.execute(
        "SELECT value FROM model_score_latest "
        "WHERE trade_date='20261020' AND ts_code='600001.SH' AND model_id='m'"
    ).fetchone()[0]
    conn.close()
    assert value == 2.0

    # 新值正常覆盖。
    writer.append(trade_date=20261020, ts_code="600001.SH", model_id="m",
                  model_version="v2", outputs=(("score", 3.0),),
                  input_ts=0, produced_at=3_000)
    up.upsert_frames(_frames(segment))
    conn = sqlite3.connect(db)
    value, version = conn.execute(
        "SELECT value, model_version FROM model_score_latest "
        "WHERE trade_date='20261020' AND ts_code='600001.SH' AND model_id='m'"
    ).fetchone()
    conn.close()
    assert (value, version) == (3.0, "v2")
    writer.close()


def test_model_id_namespace_isolates_outputs(db, segment):
    """不同模型的同名字段互不覆盖（D26/需求 §1）。"""
    with ScoreWriterV2(segment) as writer:
        writer.append(trade_date=20261020, ts_code="600001.SH", model_id="a",
                      model_version="v1", outputs=(("score", 1.0),), produced_at=1_000)
        writer.append(trade_date=20261020, ts_code="600001.SH", model_id="b",
                      model_version="v1", outputs=(("score", 9.0),), produced_at=1_000)
    ModelScoreWriter(db).upsert_frames(_frames(segment))
    conn = sqlite3.connect(db)
    rows = conn.execute(
        "SELECT model_id, value FROM model_score_latest "
        "WHERE trade_date='20261020' AND ts_code='600001.SH' ORDER BY model_id"
    ).fetchall()
    conn.close()
    assert rows == [("a", 1.0), ("b", 9.0)]
