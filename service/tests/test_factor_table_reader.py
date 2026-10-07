"""因子快照表读取器测试：按 Rust 端布局构造字节 → Python 读回。"""

import json
import os
import struct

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
