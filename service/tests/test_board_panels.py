"""看板组装：分组结构 + 13 列契约 + 缺失列不编造。"""

from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.auth.deps import get_current_user
from app.board import columns, groups, panels
from app.board import sources
from app.board.router import router as board_routes
from app.board.sources import BoardFacts


def _facts(code: str = "000001", **overrides) -> BoardFacts:
    defaults = dict(
        ts_code=f"{code}.SZ",
        code=code,
        name=f"股票{code}",
        prev_limit_times=0,
        auction_time="09:25:00",
        auction_price=11.0,
        auction_upper_limit=11.0,
        auction_pct=5.0,
        auction_amount=3.2e7,
        prev_close=10.0,
        open=10.5,
        high=11.0,
        low=10.2,
        price=11.0,
        pct_chg=8.0,
        amount=1.5e8,
        float_mv=6e9,
        upper_limit=11.0,
        is_touched=True,
        first_touch_time="09:31:00",
        first_seal_time="09:35:00",
        topics=["半导体"],
        reason="行业利好",
        news="订单事件",
    )
    defaults.update(overrides)
    return BoardFacts(**defaults)


def _tables(result: dict) -> dict[str, dict]:
    return {
        table["id"]: table
        for group in result["groups"]
        for table in group["tables"]
    }


def test_group_layout_has_four_groups_and_six_strategy_tables():
    result = panels.build_from_facts([_facts()], "20260915")
    assert result["date"] == "20260915"
    assert [group["id"] for group in result["groups"]] == ["first", "consecutive", "capacity", "news"]
    assert sum(len(group["tables"]) for group in result["groups"][:3]) == 6
    news_table = result["groups"][3]["tables"][0]
    assert news_table["id"] == "news_supplement"
    assert news_table["seal_rate"] is None


def test_every_row_carries_all_contract_columns():
    result = panels.build_from_facts([_facts()], "20260915")
    for table in _tables(result).values():
        for row in table["rows"]:
            assert set(columns.FIELDS) <= set(row)


def test_auction_table_uses_auction_time_and_auction_pct_when_no_intraday():
    """竞价表：时间取竞价快照时间；盘中涨幅缺失时降级同源的竞价涨幅。"""
    result = panels.build_from_facts(
        [_facts(pct_chg=None, first_touch_time="", is_touched=False)], "20260915"
    )
    row = _tables(result)["first_board_auction"]["rows"][0]
    assert row["time"] == "09:25:00"
    assert row["pct_chg"] == 5.0
    assert row["auction_pct"] == 5.0


def test_auction_table_uses_auction_limit_price_not_intraday_price():
    """回归：竞价表判据只用 auction_limit 同行的涨停价。

    - 历史日期无盘中快照（upper_limit 缺失）仍能筛出竞价涨停的票；
    - 盘中涨停价低于竞价价时不误判（旧实现用盘中值会把非竞价涨停的票算进来）。
    """
    historical = _facts(upper_limit=None, is_touched=False, first_touch_time="", first_seal_time="")
    tables = _tables(panels.build_from_facts([historical], "20260915"))
    assert tables["first_board_auction"]["count"] == 1

    mismatched = _facts("000002", auction_price=11.0, auction_upper_limit=12.0, upper_limit=11.0)
    tables = _tables(panels.build_from_facts([mismatched], "20260915"))
    assert tables["first_board_auction"]["count"] == 0


def test_intraday_table_keeps_pct_null_when_intraday_missing():
    """盘中表不借用竞价涨幅：盘中数据缺失时涨幅为 null（不编造）。"""
    result = panels.build_from_facts(
        [_facts(pct_chg=None, first_touch_time="09:31:00")], "20260915"
    )
    row = _tables(result)["first_board_intraday"]["rows"][0]
    assert row["time"] == "09:35:00"
    assert row["pct_chg"] is None


def test_score_and_seal_prob_come_only_from_strategy_output():
    # 打分按 (trade_date, ts_code) 匹配（strategy_id 不再作读键）
    scored = _facts("000002", strategy_scores={"score": 88.0, "seal_prob": 76.5})
    unscored = _facts("000003")
    result = panels.build_from_facts([scored, unscored], "20260915")
    rows = {row["code"]: row for row in _tables(result)["first_board_intraday"]["rows"]}
    assert rows["000002"]["score"] == 88.0
    assert rows["000002"]["seal_prob"] == 76.5
    assert rows["000003"]["score"] is None
    assert rows["000003"]["seal_prob"] is None


def test_tables_follow_pool_rules():
    """池规则：昨日涨停(连板)的标的只进连板组，昨日未涨停的只进首板组。"""
    result = panels.build_from_facts([_facts(prev_limit_times=2)], "20260915")
    tables = _tables(result)
    assert tables["first_board_intraday"]["count"] == 0
    assert tables["consecutive_intraday"]["count"] == 1
    assert tables["consecutive_auction"]["count"] == 1


def test_sealed_stock_is_not_tipping_mode():
    """翘板模式只收「曾触板但当前未封板」；已封板的不进。"""
    tables = _tables(panels.build_from_facts([_facts(is_sealed=True, is_touched=True)], "20260915"))
    assert tables["tipping_mode"]["count"] == 0


def test_tipping_mode_holds_touched_but_unsealed_stocks():
    result = panels.build_from_facts([_facts(is_sealed=False, is_touched=True)], "20260915")
    assert _tables(result)["tipping_mode"]["count"] == 1


def test_capacity_mode_uses_float_mv_or_amount():
    big_mv = _facts("000004", float_mv=groups.CAPACITY_FLOAT_MV, amount=None)
    big_amount = _facts("000005", float_mv=None, amount=groups.CAPACITY_AMOUNT)
    small = _facts("000006", float_mv=1e8, amount=1e6)
    tables = _tables(panels.build_from_facts([big_mv, big_amount, small], "20260915"))
    assert {row["code"] for row in tables["capacity_mode"]["rows"]} == {"000004", "000005"}


def test_news_rows_are_deduplicated_and_keep_reason_and_news():
    result = panels.build_from_facts([_facts("000001"), _facts("000001", float_mv=2e9)], "20260915")
    rows = result["groups"][3]["tables"][0]["rows"]
    assert len(rows) == 1
    assert rows[0]["reason"] == "行业利好"
    assert rows[0]["news"] == "订单事件"


def test_seal_rate_counts_sealed_rows():
    sealed = _facts("000007", is_sealed=True)
    unsealed = _facts("000008", is_sealed=False)
    tables = _tables(panels.build_from_facts([sealed, unsealed], "20260915"))
    assert tables["first_board_intraday"]["seal_rate"] == 50.0


def test_panels_endpoint_serializes_full_response(monkeypatch):
    """端点级：响应可 JSON 序列化，且 6 张表 + 资讯组齐全。"""
    monkeypatch.setattr(sources, "collect", lambda date: [_facts()])

    app = FastAPI()
    app.include_router(board_routes)
    app.dependency_overrides[get_current_user] = lambda: object()

    response = TestClient(app).get("/board/panels?date=20260915")
    assert response.status_code == 200
    payload = response.json()
    assert payload["date"] == "20260915"
    assert [group["id"] for group in payload["groups"]] == ["first", "consecutive", "capacity", "news"]


# ── 响应信封：缺省交易日 + 时段（契约 §3.2 / §4） ──────────────────────────────


def test_default_date_uses_panels_trade_date(monkeypatch):
    """缺省 ?date= 落在日历今日；当日无数据时看板为空，不回落到上一交易日。"""
    seen: dict[str, str] = {}

    def _collect(date: str):
        seen["date"] = date
        return [_facts()]

    monkeypatch.setattr(sources, "panels_trade_date", lambda: "20260911")
    monkeypatch.setattr(sources, "collect", _collect)

    result = panels.build_panels()
    assert result["date"] == "20260911"
    assert seen["date"] == "20260911"


def test_explicit_date_wins_over_default(monkeypatch):
    monkeypatch.setattr(sources, "panels_trade_date", lambda: "20260911")
    monkeypatch.setattr(sources, "collect", lambda date: [_facts()])
    assert panels.build_panels("20260915")["date"] == "20260915"


def test_session_follows_data_time_not_wall_clock():
    """时段由当日数据时间推导：历史日期不能用墙钟，否则显示的是今天所处时段。"""
    intraday = panels.build_from_facts([_facts()], "20260915")  # 首封 09:35
    assert intraday["market_time"] == "09:35:00"
    assert intraday["session"] == "盘中"

    auction_only = panels.build_from_facts([_facts(first_seal_time="", first_touch_time="")], "20260915")
    assert auction_only["market_time"] == "09:25:00"
    assert auction_only["session"] == "集合竞价"

    no_data = panels.build_from_facts(
        [_facts(first_seal_time="", first_touch_time="", auction_time=None)], "20260915"
    )
    assert no_data["market_time"] == ""
    assert no_data["session"] == "无数据"


def test_market_time_takes_max_of_seal_touch_and_auction():
    """市场时间 = 首封/首触/竞价三者最大值（契约 §3.2）。

    只触板未封板的标的没有首封时间，其首触时间同样要推进市场时间，
    不能退化成「首封 or 竞价」的二选一。
    """
    touched_only = _facts(first_seal_time="", first_touch_time="09:41:00")
    result = panels.build_from_facts([touched_only], "20260915")
    assert result["market_time"] == "09:41:00"
    assert result["session"] == "盘中"

    sealed = _facts(first_seal_time="09:35:00", first_touch_time="09:31:00")
    assert panels.build_from_facts([sealed], "20260915")["market_time"] == "09:35:00"


def test_strategy_table_ids_names_and_groups_match_contract_doc():
    """契约 §3 的 6 张表 id/表名/分组必须与 groups / panels 一致（表 id 即 strategy_id）。"""
    doc = Path(__file__).resolve().parents[2] / "docs" / "design" / "board" / "board-contract.md"
    if not doc.exists():
        return  # 文档未随仓库检出时跳过（表归属仍由上面的池规则断言兜底）
    rows: list[list[str]] = []
    for line in doc.read_text(encoding="utf-8").splitlines():
        if not line.startswith("| "):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) == 4 and cells[0].startswith("`"):
            rows.append(cells)
    assert rows, "未解析到契约 §3 的表清单"
    assert [row[0].strip("`") for row in rows] == [spec.id for spec in groups.STRATEGY_TABLES]
    assert [row[1] for row in rows] == [spec.name for spec in groups.STRATEGY_TABLES]

    group_of = {
        table_id: name
        for _gid, name, _subtitle, table_ids in panels.GROUP_LAYOUT
        for table_id in table_ids
    }
    for table_id, _name, doc_group, _rule in rows:
        assert group_of[table_id.strip("`")] == doc_group


def test_hidden_flag_has_no_producer_yet():
    """hidden 目前恒 false（无产出方），契约 §3.2 如实标注「开关筛不掉行」。"""
    result = panels.build_from_facts([_facts()], "20260915")
    rows = [row for table in _tables(result).values() for row in table["rows"]]
    assert rows
    assert all(row["hidden"] is False for row in rows)


def _group(result: dict, group_id: str) -> dict:
    return next(item for item in result["groups"] if item["id"] == group_id)


def test_group_metrics_are_four_price_ratios_relative_to_pre_close():
    """高开低收 = 组内可见标的等权平均的四价相对昨收涨跌幅（契约 §3.2）。"""
    metrics = _group(panels.build_from_facts([_facts()], "20260915"), "first")["metrics"]
    # pre_close=10.0，open=10.5 / high=11.0 / low=10.2 / price=11.0
    assert metrics["open_pct"] == 5.0
    assert metrics["high_pct"] == 10.0
    assert metrics["low_pct"] == 2.0
    assert metrics["close_pct"] == 10.0
    assert "high_open_low_close" not in metrics
    assert metrics["emotion"] is None
    assert metrics["position"] is None
    assert metrics["status"] == "监控中"


def test_group_metrics_count_each_symbol_once():
    """同一标的落在组内两张表（竞价 + 盘中）时只计一次。"""
    facts = [
        _facts("000001"),  # open_pct = 5.0
        _facts("000002", auction_price=10.0, open=11.0, high=11.5, low=10.9, price=11.0),  # open_pct = 10.0
    ]
    metrics = _group(panels.build_from_facts(facts, "20260915"), "first")["metrics"]
    assert metrics["open_pct"] == 7.5  # (5.0 + 10.0) / 2，不是 (5+5+10)/3


def test_group_metrics_skip_missing_samples_per_field():
    """逐项独立取有效样本：缺 pre_close 的整个标的跳过，某项无样本则该项为 null。"""
    facts = [
        _facts("000001"),  # 四项齐全
        _facts("000002", prev_close=None),  # 无昨收 → 四项都算不出
        _facts("000003", open=0.0, high=0.0, low=0.0),  # 只有 price 可用
    ]
    metrics = _group(panels.build_from_facts(facts, "20260915"), "first")["metrics"]
    assert metrics["open_pct"] == 5.0  # 只取 000001
    assert metrics["high_pct"] == 10.0
    assert metrics["low_pct"] == 2.0
    assert metrics["close_pct"] == 10.0  # 000001 与 000003 都是 11.0/10.0


def test_group_metrics_are_null_without_samples():
    """组内无任何入池标的时四项为 null，不用其它列兜底。"""
    metrics = _group(panels.build_from_facts([_facts()], "20260915"), "consecutive")["metrics"]
    assert metrics["open_pct"] is None
    assert metrics["high_pct"] is None
    assert metrics["low_pct"] is None
    assert metrics["close_pct"] is None


def test_news_group_metrics_use_its_own_deduplicated_symbols():
    """资讯组用自身的去重标的集合（同一标的只出现一次）。"""
    result = panels.build_from_facts([_facts("000001"), _facts("000001", float_mv=2e9)], "20260915")
    metrics = _group(result, "news")["metrics"]
    assert metrics["open_pct"] == 5.0
