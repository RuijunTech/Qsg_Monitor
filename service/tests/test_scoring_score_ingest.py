"""P4-02：正式分数消费（release 过滤、最新 key、重发幂等、来源列）。"""

import sqlite3
import uuid

import pytest

from app.persistence.schema import init_immutable_db
from app.runner.score_writer import ScoreWriter
from app.scoring import score_consumer
from app.supervisor import segment_manager as sm

REL = "11111111-1111-4111-8111-111111111111"
OTHER = "99999999-9999-4999-8999-999999999999"
TASK = "22222222-2222-4222-8222-222222222222"


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _setup(tmp_path, *, release_id=REL):
    seg = sm.create_score_segment(
        role="main", task_id="t1", seq=1, release_id=REL, capacity=16
    )
    db = tmp_path / "immutable.db"
    init_immutable_db(str(db))
    writer = ScoreWriter(seg.path, release_id=release_id, task_id=TASK, now_ms=lambda: 1)
    consumer = score_consumer.open_consumer(
        seg.path, db, actual_release_id=REL, task_id=TASK, activation_seq=3
    )
    return seg, writer, consumer, db


def test_writes_latest_and_trace_columns(tmp_path):
    seg, writer, consumer, db = _setup(tmp_path)
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.1, seal_prob=0.2)
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.9, seal_prob=0.8)
    report = consumer.consume()
    # 槽位布局：同一只股票只占一个槽位，本轮只读到 A.SZ 的最新一帧（覆盖了 score=0.1）。
    assert report.read == 1 and report.written == 1
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM strategy_score").fetchall()
    assert len(rows) == 1
    assert rows[0]["score"] == pytest.approx(0.9)
    assert rows[0]["release_id"] == REL
    assert rows[0]["task_id"] == TASK
    assert rows[0]["activation_seq"] == 3
    conn.close()
    writer.close(); consumer.close()


def test_frames_from_other_release_dropped(tmp_path):
    seg, writer, consumer, db = _setup(tmp_path)
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.9)
    # 手工塞一条别的 release（模拟切换瞬间残留）：低层写槽位，避免第二个写者重建段
    from app.scoring import segments as seg_mod

    frame = seg_mod.ScoreFrame(
        seq=2,
        flags=0,
        trade_date=20261018,
        ts_code="B.SZ",
        score=0.5,
        seal_prob=0.4,
        input_ts=1,
        produced_at=1,
        release_id=OTHER,
        task_id=TASK,
        strategy_id="limit_up",
    )
    import mmap

    with open(seg.path, "r+b") as fh:
        with mmap.mmap(fh.fileno(), 0) as mm:
            mm[seg_mod.SCORE_HEADER_SIZE + seg_mod.SCORE_FRAME_SIZE : seg_mod.SCORE_HEADER_SIZE + 2 * seg_mod.SCORE_FRAME_SIZE] = seg_mod.pack_frame(frame)
            mm.flush()
    report = consumer.consume()
    assert report.release_mismatch >= 1
    conn = sqlite3.connect(db)
    assert [r[0] for r in conn.execute("SELECT ts_code FROM strategy_score")] == ["A.SZ"]
    conn.close()
    writer.close(); consumer.close()


def test_resend_duplicates_are_not_rewritten(tmp_path):
    seg, writer, consumer, db = _setup(tmp_path)
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.4)
    first = consumer.consume()
    second = consumer.consume()
    assert first.written == 1
    assert second.written == 0
    writer.close(); consumer.close()


def test_release_switch_updates_in_memory(tmp_path):
    seg, writer, consumer, db = _setup(tmp_path)
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.4)
    consumer.set_actual_release(OTHER, task_id=TASK, activation_seq=4)
    report = consumer.consume()
    assert report.written == 0  # 旧 release 的帧全部丢弃
    writer.close(); consumer.close()


def test_missing_db_raises(tmp_path):
    seg, writer, consumer, db = _setup(tmp_path)
    db.unlink()
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.4)
    with pytest.raises(FileNotFoundError):
        consumer.consume()
    writer.close(); consumer.close()


def test_invalid_release_bytes_dropped(tmp_path):
    seg, writer, consumer, db = _setup(tmp_path)
    writer.append(trade_date=20261018, ts_code="A.SZ", score=0.4)
    # last frame 的 release_id 全 0 -> 非法 uuid 文本，应计为 mismatch
    consumer.actual_release_id = str(uuid.UUID(int=0))
    report = consumer.consume()
    assert report.release_mismatch == 1
    assert report.written == 0
    writer.close(); consumer.close()
