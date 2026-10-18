"""P3-06：因子段读取（表头/槽位解析、seqlock 丢弃、ver 签名、重试）。"""

import json
import struct

import pytest

from app.runner import factor_snapshot as fs
from app.supervisor import segment_manager as sm


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _key(signal, symbol):
    return signal + "\x00" + symbol


def _write_slot(path, index, key, payload, *, slot_size=1600, ver=2):
    with path.open("r+b") as fh:
        fh.seek(16 + index * slot_size)
        kb = key.encode()
        pb = json.dumps(payload).encode()
        fh.write(struct.pack("<Q", ver))
        fh.write(bytes([len(kb)]))
        fh.write(struct.pack("<I", len(pb)))
        fh.write(b"\x00" * 3)
        fh.write(kb.ljust(64, b"\x00"))
        fh.write(pb)


def _segment(tmp_path, slots=8):
    return sm.create_factor_segment(role="main", task_id="t1", slot_count=slots, slot_size=1600)


def test_read_values_and_grouping(tmp_path):
    seg = _segment(tmp_path)
    _write_slot(seg.path, 0, _key("limit_up_time", "000001.SZ"), {"value": 0.5})
    _write_slot(seg.path, 1, _key("limit_up_amount", "000001.SZ"), {"value": 1e8})
    _write_slot(seg.path, 2, _key("limit_up_time", "000002.SZ"), {"value": 0.7})
    with fs.FactorSnapshot(seg.path) as snap:
        reading = snap.read()
        assert reading.stable is True
        assert len(reading) == 3
        assert reading.values[("limit_up_time", "000001.SZ")].payload == {"value": 0.5}
        grouped = reading.by_signal()
        assert set(grouped) == {"limit_up_time", "limit_up_amount"}
        assert set(grouped["limit_up_time"]) == {"000001.SZ", "000002.SZ"}


def test_odd_version_ignored(tmp_path):
    seg = _segment(tmp_path, slots=4)
    _write_slot(seg.path, 0, _key("limit_up_time", "00001.SZ"), {"value": 1}, ver=3)
    with fs.FactorSnapshot(seg.path) as snap:
        assert len(snap.read()) == 0


def test_ver_zero_ignored(tmp_path):
    seg = _segment(tmp_path, slots=4)
    with fs.FactorSnapshot(seg.path) as snap:
        assert len(snap.read()) == 0


def test_signature_changes_on_write(tmp_path):
    seg = _segment(tmp_path, slots=4)
    with fs.FactorSnapshot(seg.path) as snap:
        before = snap.signature()
        _write_slot(seg.path, 2, _key("limit_up_time", "00001.SZ"), {"value": 1})
        assert snap.signature() != before


def test_flink_and_name_resolution(tmp_path):
    seg = _segment(tmp_path, slots=4)
    assert fs.resolve_segment_path(seg.flink_path) == seg.path
    assert fs.resolve_segment_path(seg.name) == seg.path


def test_missing_segment_raises(tmp_path):
    with pytest.raises(fs.FactorSnapshotError):
        fs.FactorSnapshot(tmp_path / "nope")


def test_bad_magic_raises(tmp_path):
    seg = _segment(tmp_path, slots=4)
    with seg.path.open("r+b") as fh:
        fh.write(struct.pack("<I", 0xDEADBEEF))
    with pytest.raises(fs.FactorSnapshotError):
        fs.FactorSnapshot(seg.path)


def test_truncated_segment_raises(tmp_path):
    seg = _segment(tmp_path, slots=4)
    seg.path.write_bytes(seg.path.read_bytes()[:100])
    with pytest.raises(fs.FactorSnapshotError):
        fs.FactorSnapshot(seg.path)


def test_bad_key_or_payload_ignored(tmp_path):
    seg = _segment(tmp_path, slots=4)
    _write_slot(seg.path, 0, "no-separator", {"value": 1})
    _write_slot(seg.path, 1, _key("limit_up_time", "00001.SZ"), {"value": 1})
    # 非法 JSON：手写 payload
    with seg.path.open("r+b") as fh:
        base = 16 + 2 * 1600
        fh.seek(base)
        fh.write(struct.pack("<Q", 2))
        fh.write(bytes([15]))
        fh.write(struct.pack("<I", 3))
        fh.write(b"\x00" * 3)
        fh.write(_key("limit_up_time", "01").encode().ljust(64, b"\x00"))
        fh.write(b"{x}")
    with fs.FactorSnapshot(seg.path) as snap:
        assert len(snap.read()) == 1


def test_retry_marks_unstable(tmp_path, monkeypatch):
    seg = _segment(tmp_path, slots=4)
    with fs.FactorSnapshot(seg.path) as snap:
        signatures = iter([b"a", b"b", b"c", b"d"])
        monkeypatch.setattr(snap, "signature", lambda: next(signatures))
        reading = snap.read(retries=1)
        assert reading.stable is False


def test_read_is_incremental_and_picks_up_changes(tmp_path, monkeypatch):
    """增量读：无变化不重解，槽 ver 变化后必须反映新值（缓存不腐坏）。"""
    seg = _segment(tmp_path, slots=4)
    _write_slot(seg.path, 0, _key("a", "X"), {"value": 1})
    _write_slot(seg.path, 1, _key("b", "X"), {"value": 2})
    with fs.FactorSnapshot(seg.path) as snap:
        calls = {"n": 0}
        orig = snap._read_slot

        def counting(index):
            calls["n"] += 1
            return orig(index)

        monkeypatch.setattr(snap, "_read_slot", counting)
        assert len(snap.read()) == 2
        first = calls["n"]
        assert first == 2  # 冷启动：全量解码

        snap.read()
        assert calls["n"] == first  # 无变化：不重复解码

        _write_slot(seg.path, 0, _key("a", "X"), {"value": 9}, ver=4)
        reading = snap.read()
        assert reading.values[("a", "X")].payload == {"value": 9}
        assert calls["n"] == first + 1  # 只重解变化的槽
