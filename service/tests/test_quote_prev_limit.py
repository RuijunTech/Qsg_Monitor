from app.quote.prev_limit import build_prev_limit_up


def test_build_prev_limit_up_filters_limit_up_only():
    rows = [
        {"ts_code": "000019.SZ", "limit": "U", "limit_times": 1},
        {"ts_code": "600000.SH", "limit": "U", "limit_times": 3},
        {"ts_code": "000002.SZ", "limit": "D", "limit_times": 1},  # 跌停，排除
        {"ts_code": "000003.SZ", "limit": "Z", "limit_times": 0},  # 炸板，排除
    ]
    result = build_prev_limit_up(rows)
    assert result == {"000019.SZ": 1, "600000.SH": 3}


def test_build_prev_limit_up_handles_missing_limit_times():
    rows = [{"ts_code": "000019.SZ", "limit": "U"}]
    result = build_prev_limit_up(rows)
    assert result == {"000019.SZ": 1}  # 缺 limit_times 默认按 1 板
