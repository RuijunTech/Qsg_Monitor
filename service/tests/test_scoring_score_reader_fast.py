"""分数段快速扫描（numpy 视图）与逐槽扫描必须给出完全相同的 poll 结果。

背景（CPU 排查）：1Hz 消费 65536 槽的分数段，原实现逐槽 `struct.unpack`
再逐帧 `uuid.UUID()`，占总 CPU ~12%。快速路径用零拷贝 numpy 结构化视图
一次比较整列 seq，只解变化的槽 —— 语义必须与慢路径逐字节一致。
"""

import pytest

from app.runner.score_writer import ScoreWriter
from app.scoring import segments
from app.scoring.score_reader import ScoreSegmentReader
from app.supervisor import segment_manager as sm

REL = "11111111-1111-4111-8111-111111111111"
TASK = "22222222-2222-4222-8222-222222222222"
DATE = 20261018


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _writer(tmp_path, capacity=64):
    seg = sm.create_score_segment(
        role="main", task_id="t1", seq=1, release_id=REL, capacity=capacity
    )
    writer = ScoreWriter(
        seg.path,
        release_id=REL,
        task_id=TASK,
        clock=lambda: 0.0,
        now_ms=lambda: 1_760_000_000_000,
    )
    return seg, writer


def _naive(reader: ScoreSegmentReader) -> ScoreSegmentReader:
    """强制走逐槽扫描（关掉 numpy 快速路径）。"""
    reader._rows = None
    reader._seen = None
    reader._np = None
    return reader


def _brief(result):
    return [(f.key, f.seq) for f in result.frames], result.last_seq, result.overrun


def test_fast_poll_matches_naive(tmp_path):
    seg, writer = _writer(tmp_path)
    for i in range(30):
        writer.append(trade_date=DATE, ts_code=f"{i:06d}.SZ", score=i / 100)

    fast = ScoreSegmentReader(seg.path)
    slow = _naive(ScoreSegmentReader(seg.path))
    assert fast._seen is not None  # 快速路径已启用

    assert _brief(fast.poll()) == _brief(slow.poll())  # 首轮：全表
    assert _brief(fast.poll()) == _brief(slow.poll())  # 无变化：都空

    for i in range(0, 30, 3):
        writer.append(trade_date=DATE, ts_code=f"{i:06d}.SZ", score=0.99)
    assert _brief(fast.poll()) == _brief(slow.poll())  # 只有变过的 key
    assert _brief(fast.poll()) == _brief(slow.poll())

    writer.append(trade_date=DATE, ts_code="999999.SZ", score=0.5)  # 新 key 占新槽
    assert _brief(fast.poll()) == _brief(slow.poll())

    fast.close()
    slow.close()
    writer.close()


def test_fast_poll_sees_external_slot_reset(tmp_path):
    """槽被清零后不产帧；同一 key 重新写入后必须再次可见。"""
    seg, writer = _writer(tmp_path)
    writer.append(trade_date=DATE, ts_code="000001.SZ", score=0.1)
    reader = ScoreSegmentReader(seg.path)
    index = writer._slots[(DATE, "000001.SZ")][0]
    assert [f.ts_code for f in reader.poll().frames] == ["000001.SZ"]

    with open(seg.path, "r+b") as fh:  # 模拟外部清零（release 回收槽）
        fh.seek(segments.frame_offset(index))
        fh.write(b"\x00" * segments.SCORE_FRAME_SIZE)
    assert reader.poll().frames == []

    writer.append(trade_date=DATE, ts_code="000001.SZ", score=0.7)
    frames = reader.poll().frames
    assert [(f.ts_code, f.score) for f in frames] == [("000001.SZ", pytest.approx(0.7))]
    reader.close()
    writer.close()


def test_fast_poll_decodes_fields_like_naive(tmp_path):
    seg, writer = _writer(tmp_path)
    writer.append_many(
        [
            {"trade_date": DATE, "ts_code": "000001.SZ", "score": 0.123456, "seal_prob": 0.5},
            {"trade_date": DATE, "ts_code": "600000.SH", "score": -0.25, "seal_prob": 1.0},
        ]
    )
    fast = ScoreSegmentReader(seg.path)
    slow = _naive(ScoreSegmentReader(seg.path))

    fast_frames = {f.key: f for f in fast.poll().frames}
    slow_frames = {f.key: f for f in slow.poll().frames}
    assert fast_frames.keys() == slow_frames.keys()
    for key, frame in fast_frames.items():
        other = slow_frames[key]
        assert frame == other  # ScoreFrame 是 dataclass，含 release/task/strategy 文本
        assert frame.release_id == REL
        assert frame.task_id == TASK
    fast.close()
    slow.close()
    writer.close()
