"""P3-02：supervisor 段管理（命名、创建、表头、flink、删除）。"""

import os
import struct

import pytest

from app.scoring import layout, segments
from app.supervisor import segment_manager as sm

REL = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def _shm(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def test_names_follow_contract():
    assert sm.factor_segment_name("main", "t1") == "qsg_factors_main_t1"
    assert sm.score_segment_name("candidate", "t1", 3) == "qsg_score_candidate_t1_3"
    with pytest.raises(sm.SegmentError):
        sm.factor_segment_name("other", "t1")
    with pytest.raises(sm.SegmentError):
        sm.score_segment_name("main", "t1", 0)
    with pytest.raises(sm.SegmentError):
        sm.factor_segment_name("main", "bad/../id")


def test_create_factor_segment_header_and_flink():
    seg = sm.create_factor_segment(role="main", task_id="t1", slot_count=8, slot_size=1600)
    assert seg.size == 16 + 8 * 1600
    raw = seg.path.read_bytes()[:16]
    magic, version, count, size = struct.unpack("<IIII", raw)
    assert magic == sm.FACTOR_MAGIC
    assert version == sm.FACTOR_VERSION
    assert (count, size) == (8, 1600)
    assert seg.flink_path.read_text() == seg.name
    assert seg.flink_path != seg.path  # flink 不能覆盖段文件
    meta = layout.segment_metadata_dir() / f"{seg.name}.json"
    assert meta.exists()


def test_duplicate_creation_refused():
    sm.create_factor_segment(role="main", task_id="t1", slot_count=4, slot_size=1600)
    with pytest.raises(sm.SegmentError):
        sm.create_factor_segment(role="main", task_id="t1", slot_count=4, slot_size=1600)


def test_create_score_segment(control_conn):
    seg = sm.create_score_segment(
        role="candidate",
        task_id="t1",
        seq=1,
        release_id=REL,
        capacity=16,
        conn=control_conn,
    )
    header = segments.unpack_header(seg.path.read_bytes()[:64])
    assert header.capacity == 16
    assert header.release_id == REL
    assert seg.size == segments.segment_size(16)
    row = control_conn.execute(
        "SELECT * FROM score_segments WHERE shared_memory_name = ?", (seg.name,)
    ).fetchone()
    assert row["role"] == "candidate"
    assert row["capacity"] == 16
    assert row["status"] == "ACTIVE"


def test_next_score_seq_scans_directory():
    assert sm.next_score_seq("t1", role="main") == 1
    sm.create_score_segment(role="main", task_id="t1", seq=1, release_id=REL, capacity=4)
    assert sm.next_score_seq("t1", role="main") == 2


def test_delete_segment_removes_files_and_marks_db(control_conn):
    seg = sm.create_score_segment(
        role="main", task_id="t1", seq=1, release_id=REL, capacity=4, conn=control_conn
    )
    assert sm.delete_segment(seg.name, conn=control_conn) is True
    assert not seg.path.exists()
    row = control_conn.execute(
        "SELECT status, closed_at FROM score_segments WHERE shared_memory_name = ?",
        (seg.name,),
    ).fetchone()
    assert row["status"] == "DELETED"
    assert row["closed_at"]
    assert sm.delete_segment(seg.name, conn=control_conn) is False


def test_create_score_segment_revives_deleted_row(control_conn):
    first = sm.create_score_segment(
        role="main", task_id="t1", seq=1, release_id=REL, capacity=4, conn=control_conn
    )
    assert sm.delete_segment(first.name, conn=control_conn) is True
    again = sm.create_score_segment(
        role="main", task_id="t1", seq=1, release_id=REL, capacity=8, conn=control_conn
    )
    assert again.name == first.name
    assert again.path.exists()
    row = control_conn.execute(
        "SELECT status, closed_at, capacity FROM score_segments WHERE segment_id = ?",
        (first.name,),
    ).fetchone()
    assert row["status"] == "ACTIVE"
    assert row["closed_at"] is None
    assert row["capacity"] == 8
    assert len(list(sm.shm_dir().iterdir())) == 1


def test_delete_task_segments(control_conn):
    sm.create_factor_segment(role="main", task_id="t1", slot_count=4, slot_size=1600)
    sm.create_factor_segment(role="candidate", task_id="t1", slot_count=4, slot_size=1600)
    sm.create_score_segment(role="main", task_id="t1", seq=1, release_id=REL, capacity=4)
    removed = sm.delete_task_segments("t1")
    assert set(removed) == {
        "qsg_factors_main_t1",
        "qsg_factors_candidate_t1",
        "qsg_score_main_t1_1",
    }
    assert list((sm.shm_dir()).iterdir()) == []


def test_slot_size_too_small_rejected():
    with pytest.raises(sm.SegmentError):
        sm.create_factor_segment(role="main", task_id="t1", slot_count=4, slot_size=64)


def test_metadata_written():
    seg = sm.create_factor_segment(role="main", task_id="t1", slot_count=4, slot_size=1600)
    meta = sm.write_metadata(seg)
    assert meta.exists()
    assert sm.segment_metadata(seg)["name"] == seg.name
