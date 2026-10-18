"""槽位布局：一只股票固定一个槽位，更新即覆盖，段大小恒定、永不轮转。

与 `test_scoring_score_writer/reader`（验证历史追加布局）互补：
- 写入按 `hash(ts_code) % capacity` 定位，冲突线性探测；
- 同一 `(trade_date, ts_code)` 永远落在同一槽位，不覆盖其他股票；
- 读者扫全表取每个 key 的最新值，`poll()` 只返回本轮变过的 key，没有 `overrun`。
"""

import struct

import pytest

from app.runner.score_writer import ScoreWriter, ScoreWriterError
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


def _slot_bytes(seg, index):
    offset = segments.frame_offset(index)
    return offset, seg.path.read_bytes()[offset : offset + segments.SCORE_FRAME_SIZE]


def test_new_segment_defaults_to_slot_layout(tmp_path):
    seg, writer = _writer(tmp_path)
    assert writer.header.slot_layout is True
    assert writer.header.layout == segments.SCORE_LAYOUT_SLOT
    writer.close()


def test_same_stock_reuses_its_slot(tmp_path):
    seg, writer = _writer(tmp_path)
    writer.append(trade_date=DATE, ts_code="000001.SZ", score=0.1)
    writer.append(trade_date=DATE, ts_code="000001.SZ", score=0.9)

    frames = writer.latest()
    assert len(frames) == 1
    assert frames[0].score == pytest.approx(0.9)
    assert frames[0].seq == 2  # seq 只是槽位版本号

    # 文件里只有这一个有效槽位
    with ScoreSegmentReader(seg.path) as reader:
        assert len(reader.all_frames()) == 1
        assert reader.latest_by_key()[(DATE, "000001.SZ")].score == pytest.approx(0.9)
    writer.close()


def test_distinct_stocks_get_distinct_slots(tmp_path):
    seg, writer = _writer(tmp_path, capacity=64)
    codes = [f"{i:06d}.SZ" for i in range(10)]
    for index, code in enumerate(codes):
        writer.append(trade_date=DATE, ts_code=code, score=float(index))

    with ScoreSegmentReader(seg.path) as reader:
        snapshot = reader.latest_by_key()
        assert len(reader.snapshot()) == 10
    assert set(snapshot) == {(DATE, code) for code in codes}
    writer.close()


def test_no_rotation_however_many_updates(tmp_path):
    seg, writer = _writer(tmp_path, capacity=16)
    for round_no in range(100):
        for index in range(10):
            writer.append(
                trade_date=DATE, ts_code=f"{index:06d}.SZ", score=float(round_no)
            )
    assert writer.rotation_needed() is False
    assert writer.fill_ratio <= 1.0
    writer.close()


def test_hash_collision_uses_probing(tmp_path):
    capacity = 8
    seg, writer = _writer(tmp_path, capacity=capacity)
    buckets: dict[int, str] = {}
    for i in range(200):
        code = f"{i:06d}.SZ"
        slot = segments.slot_index(code, capacity)
        if slot in buckets:
            first, second = buckets[slot], code
            break
        buckets[slot] = code
    else:  # pragma: no cover - 200 个代码必然在 8 个桶里碰撞
        pytest.skip("找不到碰撞样本")

    writer.append(trade_date=DATE, ts_code=first, score=0.1)
    writer.append(trade_date=DATE, ts_code=second, score=0.2)
    assert {f.ts_code for f in writer.latest()} == {first, second}
    writer.close()


def test_poll_returns_only_changed_keys(tmp_path):
    seg, writer = _writer(tmp_path, capacity=8)
    writer.append(trade_date=DATE, ts_code="A.SZ", score=0.1)
    writer.append(trade_date=DATE, ts_code="B.SZ", score=0.2)
    with ScoreSegmentReader(seg.path) as reader:
        assert [f.ts_code for f in reader.poll().frames] == ["A.SZ", "B.SZ"]
        assert reader.poll().frames == []
        writer.append(trade_date=DATE, ts_code="A.SZ", score=0.9)
        changed = reader.poll()
        assert [f.ts_code for f in changed.frames] == ["A.SZ"]
        assert changed.overrun is False
        # 快照仍然包含两只票的最新值（指标不能只看变更集）
        assert {f.ts_code for f in reader.snapshot()} == {"A.SZ", "B.SZ"}
    writer.close()


def test_torn_slot_is_skipped(tmp_path):
    seg, writer = _writer(tmp_path, capacity=8)
    writer.append(trade_date=DATE, ts_code="A.SZ", score=0.1)
    writer.append(trade_date=DATE, ts_code="B.SZ", score=0.2)
    writer.close()

    index = segments.slot_index("A.SZ", seg.capacity)
    offset, _ = _slot_bytes(seg, index)
    with open(seg.path, "r+b") as fh:  # 模拟写到一半（seq 未落盘）
        fh.seek(offset)
        fh.write(struct.pack("<Q", 0))

    with ScoreSegmentReader(seg.path) as reader:
        assert {f.ts_code for f in reader.snapshot()} == {"B.SZ"}
        assert [f.ts_code for f in reader.poll().frames] == ["B.SZ"]


def test_writer_resumes_seq_when_segment_is_reused(tmp_path):
    """Runner 重启但段没换（promote 之外的 crash 重建）时，seq 必须续写。"""
    seg, writer = _writer(tmp_path, capacity=8)
    writer.append(trade_date=DATE, ts_code="A.SZ", score=0.1)
    writer.append(trade_date=DATE, ts_code="A.SZ", score=0.2)
    writer.close()

    restarted = ScoreWriter(seg.path, release_id=REL, task_id=TASK, now_ms=lambda: 1)
    frame = restarted.append(trade_date=DATE, ts_code="A.SZ", score=0.3)
    assert frame.seq == 3
    restarted.close()

    with ScoreSegmentReader(seg.path) as reader:
        assert [f.ts_code for f in reader.poll().frames] == ["A.SZ"]
        assert reader.latest_by_key()[(DATE, "A.SZ")].score == pytest.approx(0.3)


def test_previous_trade_date_slot_is_reused(tmp_path):
    seg, writer = _writer(tmp_path, capacity=8)
    codes = [f"{i:06d}.SZ" for i in range(6)]
    for code in codes:
        writer.append(trade_date=20261017, ts_code=code, score=0.5)
    # 次日写同样 6 只：槽位被复用，不会因为“旧数据占位”而耗尽容量
    for code in codes:
        writer.append(trade_date=DATE, ts_code=code, score=0.6)

    with ScoreSegmentReader(seg.path) as reader:
        snapshot = reader.latest_by_key()
    assert set(snapshot) == {(DATE, code) for code in codes}
    writer.close()


def test_slot_capacity_exhausted_raises(tmp_path):
    seg, writer = _writer(tmp_path, capacity=4)
    for index in range(4):
        writer.append(trade_date=DATE, ts_code=f"{index:06d}.SZ", score=0.1)
    with pytest.raises(ScoreWriterError):
        writer.append(trade_date=DATE, ts_code="999999.SZ", score=0.1)
    writer.close()


def test_chain_prepare_upgrades_legacy_append_segment(tmp_path, monkeypatch):
    """旧版本留下的追加布局段不能给槽位写者用：prepare 就地升级到下一段。"""
    import subprocess
    import sys

    from app.scoring import layout
    from app.supervisor import chain

    monkeypatch.setenv("QSG_SHM_DIR", str(tmp_path / "shm"))
    runtime = tmp_path / "runtime"
    legacy_name = f"qsg_score_candidate_{TASK}_1"
    legacy_path = runtime / "shm" / legacy_name
    legacy_path.parent.mkdir(parents=True, exist_ok=True)
    header = segments.new_header(
        capacity=8, base_seq=1, release_id=REL, layout=segments.SCORE_LAYOUT_APPEND
    )
    legacy_path.write_bytes(segments.pack_header(header) + b"\x00" * (header.size - 64))

    params = chain.ChainParams(
        task_id=TASK,
        role="candidate",
        release_id=REL,
        factor_manifest=tmp_path / "factor-manifest.json",
        algorithm_path=tmp_path / "limit_up.pyz",
        expanded_path=tmp_path / "expanded",
        db_root=tmp_path / "mdbx",
        date="20261018",
        supervisor_url="http://127.0.0.1:9100",
        supervisor_token="test-token",
        factor_segment=f"qsg_factors_candidate_{TASK}",
        score_segment=legacy_name,
        score_segment_id=legacy_name,
        factor_flink=runtime / "segments" / f"qsg_factors_candidate_{TASK}.flink",
        score_path=legacy_path,
        runner_config_path=runtime / "runner" / TASK / "runner-config.json",
        log_dir=runtime / "logs",
        factor_bin=sys.executable,
    )
    chain_obj = chain.Chain(params=params)
    chain_obj.prepare()

    assert params.score_segment == f"qsg_score_candidate_{TASK}_2"
    with open(params.score_path, "rb") as fh:
        upgraded = segments.unpack_header(fh.read(segments.SCORE_HEADER_SIZE))
    assert upgraded.slot_layout is True
    # runner-config 指向新段名（不是绝对路径）
    assert params.runner_config().score_shared_memory == params.score_segment
