from app.score.features import (
    BUILTIN_DEFAULT_MISSING_FIELDS,
    FeatureBuilder,
    build_rows,
    parse_default_missing,
    parse_placeholder_zero,
)

REQ = [
    "limit_up_amount.value",
    "limit_up_cancel.value",
    "limit_up_cancel.cancel_count",
]


def _frame(name, symbol, values):
    return {
        "name": name,
        "symbol": symbol,
        "values": [[key, value] for key, value in values],
    }


def test_feature_builder_aggregates_signals_by_symbol():
    frames = [
        _frame("limit_up_amount", "600000.SH", [("value", 10.0)]),
        _frame(
            "limit_up_cancel",
            "600000.SH",
            [("value", 3.0), ("cancel_count", 7)],
        ),
        _frame("limit_up_amount", "000001.SZ", [("value", 5.0)]),
    ]
    builder = FeatureBuilder(REQ, default_missing={}, placeholder_zero=frozenset())

    rows, incomplete = builder.build_rows(frames, "20261010")

    assert incomplete == 1
    assert rows == [
        {
            "date": 20261010,
            "symbol": "600000.SH",
            "limit_up_amount.value": 10.0,
            "limit_up_cancel.value": 3.0,
            "limit_up_cancel.cancel_count": 7.0,
        }
    ]


def test_zero_is_a_valid_value():
    frames = [
        _frame("limit_up_amount", "600000.SH", [("value", 0.0)]),
        _frame(
            "limit_up_cancel",
            "600000.SH",
            [("value", -1.0), ("cancel_count", 0)],
        ),
    ]
    rows, incomplete = build_rows(
        frames,
        "20261010",
        REQ,
        default_missing={},
        placeholder_zero=frozenset(),
    )

    assert incomplete == 0
    assert rows[0]["limit_up_amount.value"] == 0.0
    assert rows[0]["limit_up_cancel.cancel_count"] == 0.0


def test_placeholder_zero_column_is_incomplete():
    frames = [
        _frame("limit_up_amount", "600000.SH", [("value", 1.0)]),
        _frame("limit_up_cancel", "600000.SH", [("value", 0.0), ("cancel_count", 1)]),
    ]
    rows, incomplete = build_rows(
        frames,
        "20261010",
        REQ,
        default_missing={},
        placeholder_zero={"limit_up_cancel.value"},
    )

    assert rows == []
    assert incomplete == 1


def test_default_missing_only_applies_when_field_is_absent():
    builder = FeatureBuilder(
        REQ,
        default_missing={"limit_up_cancel.value": 9.0},
        placeholder_zero=frozenset(),
    )
    frames = [
        _frame("limit_up_amount", "600000.SH", [("value", 1.0)]),
        _frame("limit_up_cancel", "600000.SH", [("value", 2.0), ("cancel_count", 1)]),
    ]

    rows, _ = builder.build_rows(frames, "20261010")
    assert rows[0]["limit_up_cancel.value"] == 2.0

    frames[1] = _frame("limit_up_cancel", "600000.SH", [("cancel_count", 1)])
    rows, incomplete = builder.build_rows(frames, "20261010")
    assert rows[0]["limit_up_cancel.value"] == 9.0
    assert incomplete == 0


def test_env_can_disable_builtin_default_missing(monkeypatch):
    monkeypatch.setenv("QSG_DEFAULT_MISSING_FIELDS", "")
    builder = FeatureBuilder.from_env(["auction_metrics_0920.value"])

    assert builder.default_missing == {}
    assert BUILTIN_DEFAULT_MISSING_FIELDS["auction_metrics_0920.value"] == 0.0
    assert parse_default_missing("a.value=1,b.value=-2,bad,x=") == {
        "a.value": 1.0,
        "b.value": -2.0,
    }
    assert parse_placeholder_zero(" a.value , b.value ,") == {
        "a.value",
        "b.value",
    }
