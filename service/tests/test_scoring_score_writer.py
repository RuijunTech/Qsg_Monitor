"""P3-08：分数段写入（seq 递增、环形覆盖、5s 重发、消费者可解析）。"""

import pytest

from app.runner.score_writer import ScoreWriter, ScoreWriterError
from app.scoring import segments
from app.supervisor import segment_manager as sm

REL = "11111111-1111-4111-8111-111111111111"
TASK = "22222222-2222-4222-8222-222222222222"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _writer(tmp_path, capacity=4, clock=None, layout=segments.SCORE_LAYOUT_APPEND):
    """本文件验证历史“追加布局”契约（环形覆盖/overrun）；槽位布局见 test_scoring_score_slots。"""
    seg = sm.create_score_segment(
        role="main", task_id="t1", seq=1, release_id=REL, capacity=capacity, layout=layout
    )
    writer = ScoreWriter(
        seg.path,
        release_id=REL,
        task_id=TASK,
        clock=clock or (lambda: 0.0),
        now_ms=lambda: 1_760_000_000_000,
    )
    return seg, writer


def _read_frame(seg, seq, capacity=4):
    offset = 64 + ((seq - 1) % capacity) * 128
    raw = seg.path.read_bytes()[offset : offset + 128]
    return segments.unpack_frame(raw)


def test_append_increments_seq(tmp_path):
    seg, writer = _writer(tmp_path)
    f1 = writer.append(trade_date=20261018, ts_code="000001.SZ", score=0.9, seal_prob=0.4)
    f2 = writer.append(trade_date=20261018, ts_code="000002.SZ", score=0.8)
    assert (f1.seq, f2.seq) == (1, 2)
    assert writer.stats.frames_written == 2
    assert _read_frame(seg, 1).ts_code == "000001.SZ"
    assert _read_frame(seg, 2).score == pytest.approx(0.8)
    assert _read_frame(seg, 2).release_id == REL
    assert _read_frame(seg, 2).task_id == TASK
    writer.close()


def test_ring_overwrites_oldest(tmp_path):
    seg, writer = _writer(tmp_path, capacity=2)
    for i in range(3):
        writer.append(trade_date=20261018, ts_code=f"00000{i}.SZ", score=0.1 * i)
    assert _read_frame(seg, 3, capacity=2).ts_code == "000002.SZ"
    assert writer.stats.last_seq == 3
    writer.close()


def test_latest_keeps_business_key(tmp_path):
    seg, writer = _writer(tmp_path)
    writer.append(trade_date=20261018, ts_code="000001.SZ", score=0.1)
    writer.append(trade_date=20261018, ts_code="000001.SZ", score=0.9)
    latest = writer.latest()
    assert len(latest) == 1
    assert latest[0].score == pytest.approx(0.9)
    assert latest[0].seq == 2
    writer.close()


def test_resend_interval(tmp_path):
    now = {"t": 0.0}
    seg, writer = _writer(tmp_path, clock=lambda: now["t"])
    writer.append(trade_date=20261018, ts_code="000001.SZ", score=0.5)
    assert writer.maybe_resend() == 0
    now["t"] = 5.0
    assert writer.maybe_resend() == 1
    assert writer.stats.resends == 1
    frame = _read_frame(seg, 2)
    assert frame.ts_code == "000001.SZ"
    assert frame.score == pytest.approx(0.5)
    assert frame.seq == 2
    writer.close()


def test_resend_all_latest(tmp_path):
    now = {"t": 0.0}
    seg, writer = _writer(tmp_path, capacity=8, clock=lambda: now["t"])
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.1)
    writer.append(trade_date=20261018, ts_code="B.SZ", score=0.2)
    now["t"] = 6.0
    assert writer.maybe_resend() == 2
    assert writer.stats.last_seq == 4
    writer.close()


def test_missing_segment_raises(tmp_path):
    with pytest.raises(ScoreWriterError):
        ScoreWriter(tmp_path / "nope", release_id=REL, task_id=TASK)


def test_writer_refreshes_mtime_so_freshness_is_observable(tmp_path):
    """mmap 写入不更新 mtime：写者要按间隔 touch，否则观测面板只会看到暴涨的年龄。"""
    import os

    clock = {"t": 0.0}
    seg, writer = _writer(tmp_path, clock=lambda: clock["t"])
    before = os.stat(seg.path).st_mtime_ns

    clock["t"] = 10.0
    writer.append(trade_date=20261020, ts_code="000001.SZ", score=0.5)
    after = os.stat(seg.path).st_mtime_ns
    assert after > before

    # 间隔内不再重复 touch（1567 帧/秒下不能每帧一次系统调用）
    clock["t"] = 10.1
    writer.append(trade_date=20261020, ts_code="000002.SZ", score=0.4)
    assert os.stat(seg.path).st_mtime_ns == after
