"""close_writer（issue #58）：按模型整块事务替换写入 model_score_close。"""

import sqlite3

from app.persistence.schema import init_immutable_db
from app.scoring.close_writer import CloseScoreWriter
from app.scoring.score_segment_v2 import ScoreFrameV2


def _frame(seq, ts_code, model_id, value, *, trade_date=20261020, produced_at=1_000):
    return ScoreFrameV2(
        seq=seq, flags=0, trade_date=trade_date, ts_code=ts_code,
        model_id=model_id, model_version="v1", input_ts=500, produced_at=produced_at,
        release_id="rel-close", task_id="close_20261020",
        outputs=(("score", value), ("seal_prob", 0.9)),
    )


def _rows(db, model_id=None):
    conn = sqlite3.connect(db)
    try:
        sql = ("SELECT trade_date, ts_code, model_id, output_name, value FROM model_score_close")
        if model_id:
            sql += f" WHERE model_id='{model_id}'"
        return sorted(conn.execute(sql).fetchall())
    finally:
        conn.close()


def test_replace_frames_writes_rows(tmp_path):
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)
    written = CloseScoreWriter(db).replace_frames([
        _frame(1, "600001.SH", "stub_a", 10.0),
        _frame(2, "600002.SH", "stub_a", 20.0),
        _frame(3, "600001.SH", "stub_b", 0.5),
    ])
    assert written == {"stub_a": 4, "stub_b": 2}  # 行数 = 标的 × 输出
    assert len(_rows(db)) == 6


def test_replace_is_whole_block_per_model(tmp_path):
    """同日重跑：该模型旧行整块被替换（不能与旧截面混合），别的模型不动。"""
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)
    writer = CloseScoreWriter(db)
    writer.replace_frames([
        _frame(1, "600001.SH", "stub_a", 10.0),
        _frame(2, "600002.SH", "stub_a", 20.0),
        _frame(3, "600001.SH", "stub_b", 0.5),
    ])
    # 重跑：stub_a 只剩一个标的（池变了），stub_b 不在本次帧里 → 旧结果保留。
    written = writer.replace_frames([_frame(4, "600009.SH", "stub_a", 99.0, produced_at=2_000)])
    assert written == {"stub_a": 2}
    rows_a = _rows(db, "stub_a")
    assert rows_a == [
        ("20261020", "600009.SH", "stub_a", "score", 99.0),
        ("20261020", "600009.SH", "stub_a", "seal_prob", 0.9),
    ]  # 600001/600002 的旧行已随整块替换删除
    assert len(_rows(db, "stub_b")) == 2  # stub_b 保留


def test_replace_frames_empty_is_noop(tmp_path):
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)
    assert CloseScoreWriter(db).replace_frames([]) == {}
    assert _rows(db) == []


def test_missing_db_raises(tmp_path):
    import pytest
    from app.scoring.close_writer import CloseScoreWriter as W
    with pytest.raises(FileNotFoundError):
        W(tmp_path / "nope.db").replace_frames([_frame(1, "600001.SH", "stub_a", 1.0)])
