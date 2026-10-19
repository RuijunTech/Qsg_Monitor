"""因子快照表读取器测试：按 Rust 端布局构造字节 → Python 读回。"""

import json
import os
import struct

import pytest

from app.persistence import factor_table_reader as reader_mod
from app.persistence.factor_table_reader import (
    HEADER_SIZE, KEY_OFF, MAGIC, PAYLOAD_OFF, FactorTableReader,
)


def _make_table(shm_path: str, slots: int, slot_size: int, entries: list[tuple[bytes, bytes]]):
    buf = bytearray(struct.pack("<IIII", MAGIC, 1, slots, slot_size) + b"\x00" * (slots * slot_size))
    for i, (k, p) in enumerate(entries):
        b = HEADER_SIZE + i * slot_size
        struct.pack_into("<Q", buf, b, 2)          # ver=2（偶、已完成）
        buf[b + 8] = len(k)
        struct.pack_into("<I", buf, b + 9, len(p))
        buf[b + KEY_OFF : b + KEY_OFF + len(k)] = k
        buf[b + PAYLOAD_OFF : b + PAYLOAD_OFF + len(p)] = p
    with open(shm_path, "wb") as f:
        f.write(buf)


def _flink(tmp_path, shm_name):
    shm = f"/dev/shm/{shm_name}"
    with open(shm, "wb"):
        pass
    flink = tmp_path / "flink"
    flink.write_text("/" + shm_name)
    return str(flink), shm


def test_read_all_and_signal_lookup(tmp_path):
    name = f"qsg_ftable_test_{os.getpid()}"
    flink, shm = _flink(tmp_path, name)
    frame = {"name": "limit_up_time", "symbol": "600000.SH", "values": [["value", 1.5]]}
    _make_table(shm, 8, 256, [
        (b"limit_up_time\x00600000.SH", json.dumps(frame).encode()),
        (b"limit_up_amount\x00000001.SZ", json.dumps({"name": "limit_up_amount"}).encode()),
    ])
    r = FactorTableReader(flink)
    assert r.open()
    table = r.read_all()
    assert set(table) == {("limit_up_time", "600000.SH"), ("limit_up_amount", "000001.SZ")}
    assert table[("limit_up_time", "600000.SH")]["values"][0][1] == 1.5
    assert len(r.read_signals()) == 2
    r.close()
    os.remove(shm)


def test_odd_version_and_empty_slots_skipped(tmp_path):
    name = f"qsg_ftable_odd_{os.getpid()}"
    flink, shm = _flink(tmp_path, name)
    _make_table(shm, 4, 128, [(b"s\x00X.SH", b"{}")])
    # 把该槽 ver 改成奇数（写入中）→ 应被跳过
    with open(shm, "r+b") as f:
        f.seek(HEADER_SIZE)
        f.write(struct.pack("<Q", 3))
    r = FactorTableReader(flink)
    assert r.open()
    assert r.read_all() == {}
    r.close()
    os.remove(shm)


def test_open_missing_or_bad_magic(tmp_path):
    r = FactorTableReader(str(tmp_path / "nope"))
    assert r.open() is False
    name = f"qsg_ftable_bad_{os.getpid()}"
    flink, shm = _flink(tmp_path, name)
    with open(shm, "wb") as f:
        f.write(b"\x00" * 64)  # magic=0
    r2 = FactorTableReader(flink)
    assert r2.open() is False
    os.remove(shm)


def test_read_changed_incremental(tmp_path):
    """首拍全量、无写入空返、原地覆盖后只返回变化槽。"""
    name = f"qsg_ftable_chg_{os.getpid()}"
    flink, shm = _flink(tmp_path, name)
    slot_size = 256
    a = {"name": "a", "symbol": "600000.SH", "values": [["value", 1.0]]}
    b = {"name": "b", "symbol": "000001.SZ", "values": [["value", 2.0]]}
    _make_table(shm, 4, slot_size, [
        (b"a\x00600000.SH", json.dumps(a).encode()),
        (b"b\x00000001.SZ", json.dumps(b).encode()),
    ])
    r = FactorTableReader(flink)
    assert r.open()
    assert set(r.read_changed()) == {("a", "600000.SH"), ("b", "000001.SZ")}
    assert r.read_changed() == {}  # 没有写入 → 一拍也不解码

    # 原地覆盖 b 槽（slot#1）：payload 换新 + ver 2 → 4
    newb = json.dumps({"name": "b", "symbol": "000001.SZ", "values": [["value", 3.0]]}).encode()
    base = HEADER_SIZE + slot_size
    with open(shm, "r+b") as f:
        f.seek(base + 9)
        f.write(struct.pack("<I", len(newb)))
        f.seek(base + PAYLOAD_OFF)
        f.write(newb + b"\x00" * (slot_size - PAYLOAD_OFF - len(newb)))
        f.seek(base)
        f.write(struct.pack("<Q", 4))

    changed = r.read_changed()
    assert set(changed) == {("b", "000001.SZ")}
    assert changed[("b", "000001.SZ")]["values"][0][1] == 3.0
    r.close()
    os.remove(shm)


@pytest.mark.skipif(reader_mod._np is None, reason="numpy 未安装，无法对比两条路径")
def test_read_changed_numpy_matches_python(tmp_path):
    """向量化路径与纯 Python 回退路径结果必须逐字一致。"""
    name = f"qsg_ftable_np_{os.getpid()}"
    flink, shm = _flink(tmp_path, name)
    entries = [
        (b"a\x00600000.SH", json.dumps({"name": "a", "values": [["value", 1.5]]}).encode()),
        (b"b\x00000001.SZ", b"{}"),
    ]
    _make_table(shm, 8, 256, entries)
    # slot#3 写入中（奇 ver）→ 两条路径都该跳过
    with open(shm, "r+b") as f:
        f.seek(HEADER_SIZE + 3 * 256)
        f.write(struct.pack("<Q", 3))

    r_np = FactorTableReader(flink)
    assert r_np.open()
    assert r_np._seen_vers_np is not None

    r_py = FactorTableReader(flink)
    assert r_py.open()
    r_py._seen_vers_np = None  # 强制纯 Python 路径

    for _ in range(2):  # 第二次两路都应为空
        assert r_np.read_changed() == r_py.read_changed()
    r_np.close()
    r_py.close()
    os.remove(shm)
