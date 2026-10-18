"""P3-02：分数段二进制布局（P3-08 写 / P4-01 读的共享契约）。"""

import pytest

from app.scoring import segments

REL = "11111111-1111-4111-8111-111111111111"
TASK = "22222222-2222-4222-8222-222222222222"


def _frame(seq=1, **kwargs):
    params = dict(
        seq=seq,
        trade_date=20261018,
        ts_code="000001.SZ",
        score=0.87,
        seal_prob=0.42,
        input_ts=1_760_000_000_000,
        produced_at=1_760_000_000_100,
        release_id=REL,
        task_id=TASK,
        strategy_id="limit_up",
    )
    params.update(kwargs)
    return segments.ScoreFrame(**params)


def test_struct_sizes():
    assert segments.SCORE_HEADER_SIZE == 64
    assert segments.SCORE_FRAME_SIZE == 128
    assert segments.segment_size(10) == 64 + 128 * 10


def test_header_roundtrip():
    header = segments.new_header(capacity=100, base_seq=7, release_id=REL, created_ms=123)
    raw = segments.pack_header(header)
    assert len(raw) == segments.SCORE_HEADER_SIZE
    parsed = segments.unpack_header(raw)
    assert parsed == header
    assert parsed.size == 64 + 128 * 100


def test_frame_roundtrip():
    frame = _frame()
    raw = segments.pack_frame(frame)
    assert len(raw) == segments.SCORE_FRAME_SIZE
    parsed = segments.unpack_frame(raw)
    assert (parsed.seq, parsed.trade_date, parsed.ts_code) == (frame.seq, frame.trade_date, frame.ts_code)
    assert parsed.score == pytest.approx(frame.score)
    assert parsed.seal_prob == pytest.approx(frame.seal_prob)
    assert (parsed.release_id, parsed.task_id, parsed.strategy_id) == (
        frame.release_id, frame.task_id, frame.strategy_id
    )
    assert frame.key == (20261018, "000001.SZ")
    assert frame.valid is True


def test_frame_with_other_offsets():
    buffer = b"\x00" * 32 + segments.pack_frame(_frame(seq=9))
    assert segments.unpack_frame(buffer, 32).seq == 9


def test_bad_magic_rejected():
    header = segments.new_header(capacity=1, base_seq=1, release_id=REL)
    raw = bytearray(segments.pack_header(header))
    raw[0:4] = b"XXXX"
    with pytest.raises(segments.SegmentFormatError):
        segments.unpack_header(bytes(raw))


def test_bad_version_rejected():
    header = segments.new_header(capacity=1, base_seq=1, release_id=REL)
    raw = bytearray(segments.pack_header(header))
    raw[4:8] = (2).to_bytes(4, "little")
    with pytest.raises(segments.SegmentFormatError):
        segments.unpack_header(bytes(raw))


def test_truncated_header_rejected():
    with pytest.raises(segments.SegmentFormatError):
        segments.unpack_header(b"\x00" * 10)


def test_truncated_frame_rejected():
    with pytest.raises(segments.SegmentFormatError):
        segments.unpack_frame(b"\x00" * 10)


def test_bad_uuid_rejected():
    with pytest.raises(segments.SegmentFormatError):
        segments.new_header(capacity=1, base_seq=1, release_id="not-a-uuid")


def test_overlong_text_rejected():
    with pytest.raises(segments.SegmentFormatError):
        segments.pack_frame(_frame(ts_code="A" * 20))


def test_zero_capacity_rejected():
    with pytest.raises(segments.SegmentFormatError):
        segments.new_header(capacity=0, base_seq=1, release_id=REL)
    with pytest.raises(segments.SegmentFormatError):
        segments.segment_size(0)


def test_invalid_flag_property():
    frame = _frame(flags=0)
    assert frame.valid is False


def test_flags_survive_roundtrip():
    frame = _frame(flags=0)
    assert segments.unpack_frame(segments.pack_frame(frame)).flags == 0
