from app.score.features import (
    BUILTIN_DEFAULT_MISSING_FALLBACK,
    BUILTIN_DEFAULT_MISSING_FIELDS,
    FeatureBuilder,
    build_rows,
    parse_default_missing,
    parse_fallback_missing,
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


def test_fallback_missing_fills_any_absent_column():
    """全局兜底：未逐列列出默认值的缺失列也按 0 补齐，行不再判 incomplete。"""
    builder = FeatureBuilder(
        REQ,
        default_missing={},
        placeholder_zero=frozenset(),
        fallback_missing=0.0,
    )
    frames = [_frame("limit_up_amount", "000001.SZ", [("value", 5.0)])]

    rows, incomplete = builder.build_rows(frames, "20261010")

    assert incomplete == 0
    assert rows == [
        {
            "date": 20261010,
            "symbol": "000001.SZ",
            "limit_up_amount.value": 5.0,
            "limit_up_cancel.value": 0.0,
            "limit_up_cancel.cancel_count": 0.0,
        }
    ]


def test_fallback_missing_none_keeps_incomplete_behavior():
    """fallback_missing=None（直接构造默认）时缺列仍判 incomplete。"""
    builder = FeatureBuilder(REQ, default_missing={}, placeholder_zero=frozenset())
    rows, incomplete = builder.build_rows(
        [_frame("limit_up_amount", "000001.SZ", [("value", 5.0)])], "20261010"
    )

    assert rows == []
    assert incomplete == 1


def test_placeholder_zero_wins_over_fallback():
    """占位列即使被全局兜底填 0，也仍判 incomplete（0 表示「未算出」）。"""
    builder = FeatureBuilder(
        REQ,
        default_missing={},
        placeholder_zero={"limit_up_cancel.value"},
        fallback_missing=0.0,
    )
    rows, incomplete = builder.build_rows(
        [_frame("limit_up_amount", "000001.SZ", [("value", 5.0)])], "20261010"
    )

    assert rows == []
    assert incomplete == 1


def test_from_env_enables_builtin_fallback_and_can_disable(monkeypatch):
    monkeypatch.delenv("QSG_DEFAULT_MISSING_FALLBACK", raising=False)
    assert FeatureBuilder.from_env(REQ).fallback_missing == 0.0
    assert BUILTIN_DEFAULT_MISSING_FALLBACK == 0.0

    monkeypatch.setenv("QSG_DEFAULT_MISSING_FALLBACK", "")
    assert FeatureBuilder.from_env(REQ).fallback_missing is None

    monkeypatch.setenv("QSG_DEFAULT_MISSING_FALLBACK", "-1")
    assert FeatureBuilder.from_env(REQ).fallback_missing == -1.0

    assert parse_fallback_missing(None, default=0.0) == 0.0
    assert parse_fallback_missing("none", default=0.0) is None
    assert parse_fallback_missing("garbage", default=0.0) == 0.0
