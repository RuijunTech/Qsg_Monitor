"""P4-01：分数段消费者读取（增量位点、环形覆盖标记、最新业务 key）。"""

import pytest

from app.runner.score_writer import ScoreWriter
from app.scoring import segments
from app.scoring.score_reader import ScoreReaderError, ScoreSegmentReader
from app.supervisor import segment_manager as sm

REL = "11111111-1111-4111-8111-111111111111"
TASK = "22222222-2222-4222-8222-222222222222"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _pair(tmp_path, capacity=8, layout=segments.SCORE_LAYOUT_APPEND):
    """本文件验证历史“追加布局”契约；槽位布局见 test_scoring_score_slots。"""
    seg = sm.create_score_segment(
        role="main", task_id="t1", seq=1, release_id=REL, capacity=capacity, layout=layout
    )
    writer = ScoreWriter(seg.path, release_id=REL, task_id=TASK, now_ms=lambda: 1)
    reader = ScoreSegmentReader(seg.path)
    return seg, writer, reader


def test_incremental_poll(tmp_path):
    seg, writer, reader = _pair(tmp_path)
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.1)
    writer.append(trade_date=20261018, ts_code="B.SZ", score=0.2)
    first = reader.poll()
    assert [f.ts_code for f in first.frames] == ["A.SZ", "B.SZ"]
    assert first.last_seq == 2 and first.overrun is False
    assert reader.poll().frames == []
    writer.append(trade_date=20261018, ts_code="C.SZ", score=0.3)
    third = reader.poll()
    assert [f.ts_code for f in third.frames] == ["C.SZ"]
    assert third.last_seq == 3
    writer.close(); reader.close()


def test_overrun_flagged(tmp_path):
    seg, writer, reader = _pair(tmp_path, capacity=4)
    for i in range(6):
        writer.append(trade_date=20261018, ts_code=f"A{i}.SZ", score=0.0)
    result = reader.poll()
    assert result.overrun is True
    assert result.skipped == 2  # seq 1、2 已被覆盖
    assert result.last_seq == 6
    assert [f.seq for f in result.frames] == [3, 4, 5, 6]
    writer.close(); reader.close()


def test_latest_by_business_key(tmp_path):
    seg, writer, reader = _pair(tmp_path)
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.1)
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.9)
    writer.append(trade_date=20261019, ts_code="A.SZ", score=0.5)
    latest = reader.latest_by_key()
    assert latest[(20261018, "A.SZ")].score == pytest.approx(0.9)
    assert latest[(20261019, "A.SZ")].score == pytest.approx(0.5)
    writer.close(); reader.close()


def test_missing_and_truncated(tmp_path):
    with pytest.raises(ScoreReaderError):
        ScoreSegmentReader(tmp_path / "nope")
    seg = sm.create_score_segment(
        role="main", task_id="t1", seq=1, release_id=REL, capacity=4,
        layout=segments.SCORE_LAYOUT_APPEND,
    )
    seg.path.write_bytes(b"\x00" * 10)
    with pytest.raises(ScoreReaderError):
        ScoreSegmentReader(seg.path)


def test_reader_starts_at_base_seq(tmp_path):
    seg = sm.create_score_segment(
        role="candidate", task_id="t1", seq=1, release_id=REL, capacity=4,
        base_seq=100, layout=segments.SCORE_LAYOUT_APPEND,
    )
    writer = ScoreWriter(seg.path, release_id=REL, task_id=TASK, now_ms=lambda: 1)
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.1)
    with ScoreSegmentReader(seg.path) as reader:
        assert reader.last_seq == 99
        assert [f.seq for f in reader.poll().frames] == [100]
    writer.close()
