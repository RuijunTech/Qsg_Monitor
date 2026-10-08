"""Tests for TopicWindow — 近10天题材滑动窗口。"""
import pytest
from unittest.mock import MagicMock
from app.sector.topic_window import KPL_PAGE_SIZE, TopicWindow

MOCK_TRADE_DATES = [
    "20260910", "20260909", "20260908", "20260907", "20260904",
    "20260903", "20260902", "20260901", "20260831", "20260830",
]


def _make_kpl_rows(date: str, topics: list[tuple]) -> list[dict]:
    """topics: [(ts_code, name, con_code, hot_num, desc)]"""
    return [
        {
            "ts_code":    t[0],
            "name":       t[1],
            "con_code":   t[2],
            "hot_num":    t[3],
            "desc":       t[4],
            "trade_date": date,
        }
        for t in topics
    ]


def test_build_deduplicates_across_days():
    """同一题材出现多天，只保留一条，成分股取并集。"""
    client = MagicMock()
    client.get_trade_dates.return_value = MOCK_TRADE_DATES[:2]

    day1 = _make_kpl_rows("20260910", [
        ("000025.KP", "AI硬件", "000001.SZ", 1000, "desc1"),
        ("000025.KP", "AI硬件", "000002.SZ", 1000, "desc2"),
    ])
    day2 = _make_kpl_rows("20260909", [
        ("000025.KP", "AI硬件", "000001.SZ", 900, "desc1"),
        ("000025.KP", "AI硬件", "000003.SZ", 900, "desc3"),  # 新成分股
    ])
    client.fetch.side_effect = [day1, day2]

    tw = TopicWindow.build(client, today="20260910", window_days=2)
    assert "000025.KP" in tw.topics
    members = tw.get_members("000025.KP")
    assert set(members) == {"000001.SZ", "000002.SZ", "000003.SZ"}


def test_active_flag():
    """今日有数据的题材 active=True，窗口内但今日无数据的 active=False。"""
    client = MagicMock()
    client.get_trade_dates.return_value = ["20260910", "20260909"]

    day1 = _make_kpl_rows("20260910", [
        ("000025.KP", "AI硬件", "000001.SZ", 1000, "d"),
    ])
    day2 = _make_kpl_rows("20260909", [
        ("000025.KP", "AI硬件", "000001.SZ", 900, "d"),
        ("000999.KP", "旧题材",  "000002.SZ", 500, "d"),  # 今日无此题材
    ])
    client.fetch.side_effect = [day1, day2]

    tw = TopicWindow.build(client, today="20260910", window_days=2)
    assert tw.topics["000025.KP"]["active"] is True
    assert tw.topics["000999.KP"]["active"] is False


def test_active_falls_back_to_latest_date_with_data():
    """today 无数据（盘中 kpl 未发布）时，active 回退到窗口内最近一个有数据的交易日。"""
    client = MagicMock()
    client.get_trade_dates.return_value = ["20261008", "20260930", "20260929"]

    today_empty: list[dict] = []  # 20261008（当日，18:30 后才发布）
    day_prev = _make_kpl_rows("20260930", [
        ("000111.KP", "化债概念", "002547.SZ", 525, "d"),
    ])
    day_before = _make_kpl_rows("20260929", [
        ("000111.KP", "化债概念", "002547.SZ", 500, "d"),
        ("000999.KP", "旧题材", "000002.SZ", 300, "d"),
    ])
    client.fetch.side_effect = [today_empty, day_prev, day_before]

    tw = TopicWindow.build(client, today="20261008", window_days=3)
    assert tw.topics["000111.KP"]["active"] is True   # 回退到 20260930
    assert tw.topics["000999.KP"]["active"] is False  # 仅更早日期出现
    assert tw.active_topics() == ["000111.KP"]


def test_all_dates_empty_keeps_everything_inactive():
    """窗口内全部交易日都无数据时，不留任何 active（不编造）。"""
    client = MagicMock()
    client.get_trade_dates.return_value = ["20261008", "20260930"]
    client.fetch.return_value = []

    tw = TopicWindow.build(client, today="20261008", window_days=2)
    assert tw.topics == {}
    assert tw.active_topics() == []


def test_paging_fetches_all_rows():
    """单日满一页时按 limit/offset 翻页取全（否则每天只拿到前 3000 行）。"""
    client = MagicMock()
    client.get_trade_dates.return_value = ["20260910"]
    page1 = _make_kpl_rows("20260910", [
        ("000001.KP", "A", f"{i:06d}.SZ", 1, "d") for i in range(KPL_PAGE_SIZE)
    ])
    page2 = _make_kpl_rows("20260910", [
        ("000002.KP", "B", f"{i:06d}.SZ", 1, "d") for i in range(5)
    ])
    client.fetch.side_effect = [page1, page2]

    tw = TopicWindow.build(client, today="20260910", window_days=1)
    assert set(tw.topics) == {"000001.KP", "000002.KP"}
    assert len(client.fetch.call_args_list) == 2
    assert client.fetch.call_args_list[0].args[1]["offset"] == 0
    assert client.fetch.call_args_list[1].args[1]["offset"] == KPL_PAGE_SIZE


def test_stock_topics_inverted_index():
    """股票→题材的倒排索引正确。"""
    client = MagicMock()
    client.get_trade_dates.return_value = ["20260910"]
    rows = _make_kpl_rows("20260910", [
        ("000025.KP", "AI硬件", "000001.SZ", 1000, "d"),
        ("000207.KP", "金属铜", "000001.SZ",  500, "d"),
        ("000207.KP", "金属铜", "000002.SZ",  500, "d"),
    ])
    client.fetch.return_value = rows

    tw = TopicWindow.build(client, today="20260910", window_days=1)
    assert set(tw.get_topics_for_stock("000001.SZ")) == {"000025.KP", "000207.KP"}
    assert tw.get_topics_for_stock("000002.SZ") == ["000207.KP"]
    assert tw.get_topics_for_stock("999999.SZ") == []


def test_get_members_unknown_topic_returns_empty():
    """查询不存在题材时返回空列表。"""
    client = MagicMock()
    client.get_trade_dates.return_value = ["20260910"]
    client.fetch.return_value = []

    tw = TopicWindow.build(client, today="20260910", window_days=1)
    assert tw.get_members("nonexistent.KP") == []


def test_active_topics_helper():
    """active_topics() 只返回当日活跃题材。"""
    client = MagicMock()
    client.get_trade_dates.return_value = ["20260910", "20260909"]

    day1 = _make_kpl_rows("20260910", [
        ("000025.KP", "AI硬件", "000001.SZ", 1000, "d"),
    ])
    day2 = _make_kpl_rows("20260909", [
        ("000999.KP", "旧题材", "000002.SZ", 500, "d"),
    ])
    client.fetch.side_effect = [day1, day2]

    tw = TopicWindow.build(client, today="20260910", window_days=2)
    assert tw.active_topics() == ["000025.KP"]
    assert "000999.KP" not in tw.active_topics()
