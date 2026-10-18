"""因子输入 / 分数输出契约常量（任务 P1-03）。"""

import pytest

from app.scoring import contracts
from app.scoring.contracts import (
    FACTOR_COUNT,
    FACTOR_NAMES,
    FACTOR_ORDER,
    SCORE_BUSINESS_KEY,
    SCORE_FRAME_FIELD_NAMES,
    ContractError,
    as_contract_json,
    check_factor_order,
    require_factor_order,
    score_field_types,
    score_frame_to_dict,
)


def test_factor_catalog_matches_documented_eight():
    assert FACTOR_COUNT == 8
    assert FACTOR_NAMES == (
        "limit_up_time",
        "limit_up_amount",
        "limit_up_cancel",
        "limit_up_strength",
        "limit_up_jump",
        "limit_up_momentum",
        "auction_metrics_0920",
        "tw_active_order_flow_decay10m",
    )
    assert FACTOR_ORDER == {name: i for i, name in enumerate(FACTOR_NAMES)}


def test_check_factor_order_accepts_exact_sequence():
    assert check_factor_order(FACTOR_NAMES) == []


def test_check_factor_order_reports_missing_unknown_duplicate_and_order():
    assert any("缺少因子" in e for e in check_factor_order(FACTOR_NAMES[1:]))
    bad = list(FACTOR_NAMES)
    bad[-1] = "nope"
    errors = check_factor_order(bad)
    assert any("缺少因子" in e for e in errors)
    assert any("未知因子" in e for e in errors)

    duplicated = (FACTOR_NAMES[0], FACTOR_NAMES[0]) + FACTOR_NAMES[2:]
    assert any("重复因子" in e for e in check_factor_order(duplicated))

    reversed_names = tuple(reversed(FACTOR_NAMES))
    assert any("因子顺序不符" in e for e in check_factor_order(reversed_names))


def test_require_factor_order_raises_with_all_errors():
    with pytest.raises(ContractError) as exc:
        require_factor_order(("a",))
    assert exc.value.errors


def test_score_frame_contract_fields_and_types():
    assert SCORE_FRAME_FIELD_NAMES == (
        "seq",
        "release_id",
        "task_id",
        "strategy_id",
        "trade_date",
        "ts_code",
        "score",
        "seal_prob",
        "input_ts",
        "produced_at",
    )
    types = score_field_types()
    assert types["seq"] == "int"
    assert types["score"] == "float"
    assert types["ts_code"] == "str"
    assert SCORE_BUSINESS_KEY == ("trade_date", "ts_code")


def test_score_frame_to_dict_orders_by_contract():
    class Frame:
        seq = 1
        release_id = "r"
        task_id = "t"
        strategy_id = "s"
        trade_date = "20261018"
        ts_code = "600000.SH"
        score = 0.9
        seal_prob = 0.8
        input_ts = 1.0
        produced_at = 2.0

    data = score_frame_to_dict(Frame())
    assert tuple(data) == SCORE_FRAME_FIELD_NAMES
    assert data["ts_code"] == "600000.SH"


def test_missing_factor_policy_is_fill_zero_and_skip_invalid():
    # 决策 D1：填 0 且保持 skip_invalid=True
    assert contracts.FACTOR_MISSING_FILL_VALUE == 0.0
    assert contracts.PREDICT_SKIP_INVALID is True


def test_resend_and_switch_constants():
    assert contracts.SCORE_RESEND_INTERVAL_S == 5.0
    assert contracts.SCORE_SEGMENT_SWITCH_RATIO == 0.8


def test_contract_json_snapshot_contains_all_parts():
    snapshot = as_contract_json()
    assert snapshot["factor_schema_version"] == contracts.FACTOR_SCHEMA_VERSION
    assert snapshot["factors"] == list(FACTOR_NAMES)
    assert len(snapshot["score_frame_fields"]) == len(SCORE_FRAME_FIELD_NAMES)
    assert snapshot["score_business_key"] == list(SCORE_BUSINESS_KEY)
