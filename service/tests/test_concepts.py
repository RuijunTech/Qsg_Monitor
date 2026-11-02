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


def _fake_api(index_rows, member_rows):
    """假远程接口：返回 (fetch_ths_index, fetch_ths_members, calls)。"""
    calls: list[tuple[str, dict]] = []

    def fetch_ths_index(index_type):
        calls.append(("ths_index", {"type": index_type}))
        return index_rows.get(index_type, [])

    def fetch_ths_members(con_code):
        calls.append(("ths_member", {"con_code": con_code}))
        return member_rows.get(con_code, [])

    return fetch_ths_index, fetch_ths_members, calls


def _patch_api(monkeypatch, index_rows, member_rows):
    idx, mem, calls = _fake_api(index_rows, member_rows)
    monkeypatch.setattr(concepts, "fetch_ths_index", idx)
    monkeypatch.setattr(concepts, "fetch_ths_members", mem)
    return calls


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
    _patch_api(monkeypatch, INDEX_ROWS, member_rows)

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
    _patch_api(monkeypatch, INDEX_ROWS, member_rows)

    assert concepts.load_fallback_topics(["002242.SZ"]) == {"002242.SZ": ["小家电"]}


def test_fallback_caches_per_code(monkeypatch):
    member_rows = {
        "000001.SZ": [{"ts_code": "886033.TI", "end_date": None}],
        "000002.SZ": [{"ts_code": "885959.TI", "end_date": None}],
    }
    calls = _patch_api(monkeypatch, INDEX_ROWS, member_rows)

    first = concepts.load_fallback_topics(["000001.SZ", "000002.SZ"])
    assert first == {"000001.SZ": ["CPO"], "000002.SZ": ["PCB概念"]}
    member_calls = [c for c in calls if c[0] == "ths_member"]
    assert len(member_calls) == 2

    # 第二次只读缓存，不再访问远程接口
    second = concepts.load_fallback_topics(["000001.SZ", "000002.SZ"])
    assert second == first
    assert len([c for c in calls if c[0] == "ths_member"]) == 2


def test_fallback_disabled_by_env(monkeypatch):
    monkeypatch.setenv("BOARD_TOPIC_FALLBACK", "0")
    calls = _patch_api(monkeypatch, INDEX_ROWS, {})

    assert concepts.load_fallback_topics(["000001.SZ"]) == {}
    assert calls == []


def test_fallback_survives_api_failure(monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("remote api down")

    monkeypatch.setattr(concepts, "fetch_ths_index", broken)
    monkeypatch.setattr(concepts, "fetch_ths_members", broken)
    assert concepts.load_fallback_topics(["000001.SZ"]) == {}
