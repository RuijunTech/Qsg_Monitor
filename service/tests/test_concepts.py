"""概念兜底（同花顺）单元测试。"""
from __future__ import annotations

import pytest

from app.board import concepts


@pytest.fixture(autouse=True)
def _reset_concept_cache(monkeypatch):
    """清空进程内缓存，并允许调用兜底（conftest 默认关闭）。"""
    monkeypatch.setenv("BOARD_TOPIC_FALLBACK", "1")
    monkeypatch.setattr(concepts, "_CACHE_DAY", None)
    monkeypatch.setattr(concepts, "_INDEX_MAP", None)
    monkeypatch.setattr(concepts, "_TOPIC_CACHE", {})
    monkeypatch.setattr(concepts, "_API_FAILED", False)


def _fake_query(index_rows, member_rows):
    calls: list[tuple[str, dict]] = []

    def query(api_name, params, **kwargs):
        calls.append((api_name, dict(params)))
        if api_name == "ths_index":
            return index_rows.get(params.get("type"), [])
        if api_name == "ths_member":
            return member_rows.get(params.get("con_code"), [])
        raise AssertionError(api_name)

    return query, calls


INDEX_ROWS = {
    "N": [
        {"ts_code": "886033.TI", "name": "CPO", "type": "N", "end_date": None},
        {"ts_code": "885959.TI", "name": "PCB概念", "type": "N", "end_date": None},
        {"ts_code": "885500.TI", "name": "人工智能", "type": "N", "end_date": None},
        {"ts_code": "885000.TI", "name": "融资融券", "type": "N", "end_date": None},
        {"ts_code": "885999.TI", "name": "已退板块", "type": "N", "end_date": "20260101"},
    ],
    "I": [
        {"ts_code": "881101.TI", "name": "小家电", "type": "I", "end_date": None},
    ],
}


def test_generic_filter():
    assert concepts._is_generic("融资融券")
    assert concepts._is_generic("上证380成份股")
    assert concepts._is_generic("2026中报预增")
    assert not concepts._is_generic("PCB概念")
    assert not concepts._is_generic("人工智能")


def test_fallback_prefers_newer_concepts_and_filters_generic(monkeypatch):
    member_rows = {
        "000001.SZ": [
            {"ts_code": "886033.TI", "end_date": None},
            {"ts_code": "885959.TI", "end_date": None},
            {"ts_code": "885500.TI", "end_date": None},
            {"ts_code": "885000.TI", "end_date": None},
            {"ts_code": "885999.TI", "end_date": None},
            {"ts_code": "881101.TI", "end_date": None},
        ]
    }
    query, _ = _fake_query(INDEX_ROWS, member_rows)
    monkeypatch.setattr(concepts, "query_local", query)

    assert concepts.load_fallback_topics(["000001.SZ"]) == {
        "000001.SZ": ["CPO", "PCB概念", "人工智能"]
    }


def test_fallback_uses_industry_when_no_concept(monkeypatch):
    member_rows = {
        "002242.SZ": [
            {"ts_code": "885000.TI", "end_date": None},
            {"ts_code": "881101.TI", "end_date": None},
        ]
    }
    query, _ = _fake_query(INDEX_ROWS, member_rows)
    monkeypatch.setattr(concepts, "query_local", query)

    assert concepts.load_fallback_topics(["002242.SZ"]) == {"002242.SZ": ["小家电"]}


def test_fallback_caches_per_code(monkeypatch):
    member_rows = {
        "000001.SZ": [{"ts_code": "886033.TI", "end_date": None}],
        "000002.SZ": [{"ts_code": "885959.TI", "end_date": None}],
    }
    query, calls = _fake_query(INDEX_ROWS, member_rows)
    monkeypatch.setattr(concepts, "query_local", query)

    first = concepts.load_fallback_topics(["000001.SZ", "000002.SZ"])
    assert first == {"000001.SZ": ["CPO"], "000002.SZ": ["PCB概念"]}
    member_calls = [c for c in calls if c[0] == "ths_member"]
    assert len(member_calls) == 2

    # 第二次只读缓存，不再访问本地 API
    second = concepts.load_fallback_topics(["000001.SZ", "000002.SZ"])
    assert second == first
    assert len([c for c in calls if c[0] == "ths_member"]) == 2


def test_fallback_disabled_by_env(monkeypatch):
    monkeypatch.setenv("BOARD_TOPIC_FALLBACK", "0")
    query, calls = _fake_query(INDEX_ROWS, {})
    monkeypatch.setattr(concepts, "query_local", query)

    assert concepts.load_fallback_topics(["000001.SZ"]) == {}
    assert calls == []


def test_fallback_survives_api_failure(monkeypatch):
    def broken(api_name, params, **kwargs):
        raise RuntimeError("local api down")

    monkeypatch.setattr(concepts, "query_local", broken)
    assert concepts.load_fallback_topics(["000001.SZ"]) == {}
