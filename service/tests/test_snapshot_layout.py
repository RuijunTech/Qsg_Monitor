"""共享内存快照槽：Python 侧偏移常量快照（跨仓库 ABI，契约 §7）。

槽布局与 qsg-aggregation ``crates/quote-ingest/src/snapshot_store.rs`` 共享，Meta 区没有
版本字段——单侧改动不会报错，只会静默读到 0。因此 Rust 侧改布局时必须同批改这里。
"""

from app.persistence import snapshot_reader as reader


def test_slot_geometry():
    assert reader.SLOT_SIZE == 256
    assert reader.META_SIZE == 64
    assert reader.SLOTS_OFFSET == reader.META_SIZE


def test_slot_field_offsets_match_rust_layout():
    """偏移必须与 snapshot_store.rs 的 OFF_* 常量一致。"""
    assert reader.OFF_SYMBOL == 0
    assert reader.OFF_PRICE == 16
    assert reader.OFF_PCT_CHG == 24
    assert reader.OFF_UPPER_LIMIT == 32
    assert reader.OFF_PRE_CLOSE == 40
    assert reader.OFF_BID_P1 == 48
    assert reader.OFF_BID_V1 == 56
    assert reader.OFF_ASK_P1 == 64
    assert reader.OFF_ASK_V1 == 72
    assert reader.OFF_IS_SEALED == 80
    assert reader.OFF_SEAL_STATE == 81
    assert reader.OFF_SEAL_AMOUNT == 113
    assert reader.OFF_IS_ONE_WORD == 121
    assert reader.OFF_FIRST_SEAL_TIME_NS == 122
    assert reader.OFF_TICK_TIME_NS == 130
    assert reader.OFF_BID_P2 == 138
    assert reader.OFF_BID_V2 == 146
    assert reader.OFF_ASK_P2 == 154
    assert reader.OFF_ASK_V2 == 162
    assert reader.OFF_AMOUNT == 170  # tick acc_turover（元）→ 看板「金额」列
    assert reader.OFF_ACC_VOLUME == 178  # tick acc_volume（股）


def test_all_slot_fields_fit_inside_slot():
    fields = [
        (reader.OFF_SYMBOL, 16),
        (reader.OFF_PRICE, 8),
        (reader.OFF_PCT_CHG, 8),
        (reader.OFF_UPPER_LIMIT, 8),
        (reader.OFF_PRE_CLOSE, 8),
        (reader.OFF_BID_P1, 8),
        (reader.OFF_BID_V1, 8),
        (reader.OFF_ASK_P1, 8),
        (reader.OFF_ASK_V1, 8),
        (reader.OFF_IS_SEALED, 1),
        (reader.OFF_SEAL_STATE, 32),
        (reader.OFF_SEAL_AMOUNT, 8),
        (reader.OFF_IS_ONE_WORD, 1),
        (reader.OFF_FIRST_SEAL_TIME_NS, 8),
        (reader.OFF_TICK_TIME_NS, 8),
        (reader.OFF_BID_P2, 8),
        (reader.OFF_BID_V2, 8),
        (reader.OFF_ASK_P2, 8),
        (reader.OFF_ASK_V2, 8),
        (reader.OFF_AMOUNT, 8),
        (reader.OFF_ACC_VOLUME, 8),
    ]
    for offset, size in fields:
        assert offset + size <= reader.SLOT_SIZE, f"偏移 {offset} 的字段越过槽边界"
