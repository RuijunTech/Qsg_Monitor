"""MarketSnapshotReader：numpy 向量化路径必须与逐槽 struct 路径逐字段一致。

长槽表（5226 槽）每 0.5s 读一次，逐槽 ``struct.unpack_from`` 曾占一帧 20ms；
向量化后用 strided view + ``tolist()`` 走 C 循环。两条路径是**同一份布局的两个实现**，
所以用匿名 mmap 造假段，逐字段比对结果。
"""

import mmap
import struct

import pytest

from app.persistence import snapshot_reader as reader

pytestmark = pytest.mark.skipif(reader._np is None, reason="无 numpy，走纯 Python 路径")


def _slot(
    symbol: bytes,
    price: float,
    pct_chg: float,
    upper_limit: float,
    pre_close: float,
    bid_p1: float,
    bid_v1: int,
    ask_p1: float,
    ask_v1: int,
    is_sealed: int,
    seal_state: bytes,
    seal_amount: float,
    is_one_word: int,
    first_seal_ns: int,
    tick_ns: int,
    bid_p2: float,
    bid_v2: int,
    ask_p2: float,
    ask_v2: int,
    amount: float,
    acc_volume: int,
) -> bytes:
    buf = bytearray(reader.SLOT_SIZE)
    buf[reader.OFF_SYMBOL: reader.OFF_SYMBOL + 16] = symbol.ljust(16, b"\x00")[:16]
    struct.pack_into("<d", buf, reader.OFF_PRICE, price)
    struct.pack_into("<d", buf, reader.OFF_PCT_CHG, pct_chg)
    struct.pack_into("<d", buf, reader.OFF_UPPER_LIMIT, upper_limit)
    struct.pack_into("<d", buf, reader.OFF_PRE_CLOSE, pre_close)
    struct.pack_into("<d", buf, reader.OFF_BID_P1, bid_p1)
    struct.pack_into("<q", buf, reader.OFF_BID_V1, bid_v1)
    struct.pack_into("<d", buf, reader.OFF_ASK_P1, ask_p1)
    struct.pack_into("<q", buf, reader.OFF_ASK_V1, ask_v1)
    buf[reader.OFF_IS_SEALED] = is_sealed
    buf[reader.OFF_SEAL_STATE: reader.OFF_SEAL_STATE + 32] = seal_state.ljust(32, b"\x00")[:32]
    struct.pack_into("<d", buf, reader.OFF_SEAL_AMOUNT, seal_amount)
    buf[reader.OFF_IS_ONE_WORD] = is_one_word
    struct.pack_into("<q", buf, reader.OFF_FIRST_SEAL_TIME_NS, first_seal_ns)
    struct.pack_into("<q", buf, reader.OFF_TICK_TIME_NS, tick_ns)
    struct.pack_into("<d", buf, reader.OFF_BID_P2, bid_p2)
    struct.pack_into("<q", buf, reader.OFF_BID_V2, bid_v2)
    struct.pack_into("<d", buf, reader.OFF_ASK_P2, ask_p2)
    struct.pack_into("<q", buf, reader.OFF_ASK_V2, ask_v2)
    struct.pack_into("<d", buf, reader.OFF_AMOUNT, amount)
    struct.pack_into("<q", buf, reader.OFF_ACC_VOLUME, acc_volume)
    return bytes(buf)


def _fake_reader(slots: list[bytes]) -> reader.MarketSnapshotReader:
    meta = bytearray(reader.META_SIZE)
    struct.pack_into("<q", meta, 0, 34_200_000_000_000)  # market_time 09:30:00
    struct.pack_into("<Q", meta, 8, 42)  # tick_count
    struct.pack_into("<q", meta, 16, 34_200_000_000_000)
    struct.pack_into("<Q", meta, 24, len(slots))  # stock_count
    payload = bytes(meta) + b"".join(slots)
    mm = mmap.mmap(-1, len(payload))
    mm.write(payload)
    r = reader.MarketSnapshotReader("/dev/shm/__never__")
    r._mm = mm
    r._unique_id = "test-segment"
    return r


def test_numpy_matches_struct_path():
    slots = [
        _slot(
            b"600000.SH", 10.5, 1.1560, 11.55, 10.38, 10.49, -5, 10.50, 320,
            1, b"sealed", 12_345_600.0, 0, 34_200_000_000_000, 34_201_000_000_000,
            10.48, 7, 10.51, 9, 88_000_000.0, 8_800_000,
        ),
        bytes(reader.SLOT_SIZE),  # 空槽：symbol 为空 → 两条路径都应跳过
        _slot(
            b"000001.SZ", 0.0, 0.0, 0.0, 9.99, 0.0, 0, 0.0, 0,
            0, b"", 0.0, 1, 0, 34_199_000_000_000,
            0.0, 0, 0.0, 0, 0.0, 0,
        ),
        _slot(
            b"300750.SZ", 123.456, -3.5, 0.0, 127.9, 123.4, 123_456_789_012, 123.5, 1,
            0, b"opened", -1.5, 0, 34_190_000_000_000, 0,
            123.3, 2, 123.6, 3, 1.5e9, 1_234_567_890,
        ),
    ]
    r = _fake_reader(slots)
    try:
        fast = r.read_snapshots()
        slow = r._read_py(r.stock_count())
    finally:
        r._mm.close()
        r._mm = None

    assert set(fast) == set(slow) == {"600000.SH", "000001.SZ", "300750.SZ"}
    for code in slow:
        assert fast[code] == slow[code], code
    # 关键字段抽查（防止两条路径一起写错）
    assert fast["600000.SH"]["first_seal_time"] == "09:30:00"
    assert fast["600000.SH"]["is_sealed"] is True
    assert fast["600000.SH"]["seal_state"] == "sealed"
    assert fast["000001.SZ"]["first_seal_time"] == ""  # 0 纳秒 → 空
    assert fast["300750.SZ"]["acc_volume"] == 1_234_567_890
    assert fast["300750.SZ"]["bid_v1"] == 123_456_789_012


def test_symbols_cached_per_segment():
    """槽位→代码 映射按 (段名, unique_id, 槽数) 缓存：同段二次读不再解码。"""
    r = _fake_reader([_slot(
        b"600000.SH", 1.0, 0.0, 0.0, 1.0, 0.0, 0, 0.0, 0, 0, b"", 0.0, 0, 0, 0, 0.0, 0, 0.0, 0, 0.0, 0,
    )])
    try:
        first = r._symbols(1)
        again = r._symbols(1)
    finally:
        r._mm.close()
        r._mm = None
    assert first == ["600000.SH"]
    assert again is first  # 命中缓存（同一 list 对象）


def test_read_columns_feeds_board_rows(monkeypatch):
    """列读 + 掩码产出的共享列，必须与「逐槽 dict → begin_batch」逐字段一致。

    看板 5 张表每轮 2 次的快路径：不再组装 5226 个 dict，直接 ndarray 掩码取子集。
    这里用匿名 mmap 造假段，两条路径同源比对（含北交所/ST/空槽剔除、tick=0 跳过、
    非正价格 → 涨幅 None、以及 .005 舍入边界）。
    """
    from app.board import _snapshot_common as common

    def slot(symbol, price, pre_close, tick_ns, bid_v1=1000, upper=0.0):
        return _slot(
            symbol, price, 0.0, upper, pre_close, price, bid_v1, 0.0, 0,
            0, b"", 0.0, 0, 0, tick_ns,
            0.0, 0, 0.0, 0, 1.0e7, 1000,
        )

    ns = 34_200_000_000_000  # 09:30:00
    slots = [
        slot(b"600000.SH", 10.5, 10.38, ns),
        slot(b"830001.BJ", 10.5, 10.0, ns),          # 北交所 → 剔
        slot(b"600001.SH", 10.5, 10.0, 0),           # tick=0 空槽 → 跳
        slot(b"600002.SH", -1.0, 0.0, ns),           # 非正价格 → 涨幅 None
        slot(b"600003.SH", 102.675, 100.0, ns, bid_v1=0),  # 2.675% 舍入边界
    ]
    auto = _fake_reader(slots)
    auto._unique_id = "columnar-test"
    auto.open = lambda: True  # 假段：mmap 已就绪，不读 flink
    auto.close = lambda: None
    monkeypatch.setattr(common, "MarketSnapshotReader", lambda *a, **k: auto)
    common.set_st_codes("20260915", ["600000.SH"])  # ST → 两条路径都应剔

    try:
        columnar = common.begin_batch("20260915").rows          # 列读路径
        snapshots = {k: v for k, v in auto.read_snapshots().items()}  # dict 路径（未过滤，交给 begin_batch）
        dicts = common.begin_batch("20260915", snapshots).rows
    finally:
        auto._mm = None

    assert [r[0] for r in columnar] == ["600002.SH", "600003.SH"]
    assert columnar == dicts  # 9 个共享列逐字段一致（含涨幅）
    assert columnar[0][8] is None                      # 非正价格 → None
    assert columnar[1][8] == round((102.675 - 100.0) / 100.0 * 100.0, 2)
