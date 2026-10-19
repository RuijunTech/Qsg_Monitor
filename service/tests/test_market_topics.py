"""市场列表的题材列：占位符按 NULL、手工补录优先。"""

import sqlite3

from app.market import router


def _events_db(path, rows):
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE event_stocks ("
        "code TEXT, topic_name TEXT, calendar_day TEXT, star_score REAL,"
        " if_chance INTEGER, layer TEXT, main_id TEXT, primary_main_id TEXT)"
    )
    con.executemany("INSERT INTO event_stocks VALUES (?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()


def test_placeholder_layer_is_missing_and_manual_wins(monkeypatch, tmp_path):
    db = tmp_path / "events.db"
    _events_db(db, [
        ("001232.SZ", "PCB覆铜板电子布涨价链延续", "2026-09-28", 3.0, 0, "** **", "m1", "m1"),
        ("001232.SZ", "旧题材", "2026-09-01", 3.0, 0, "中游制造", "m1", "m1"),
    ])
    monkeypatch.setattr(router, "EVENTS_DB", db)

    monkeypatch.setattr(router, "_get_manual_topics", lambda ts_code: ["PCB概念"])
    topics, news = router._get_topics_and_news("001232.SZ")
    assert topics == ["PCB概念"]
    assert news.startswith("PCB覆铜板")

    # 无手工补录时，占位符不占位，回落到旧行的有效 layer
    monkeypatch.setattr(router, "_get_manual_topics", lambda ts_code: [])
    topics, _ = router._get_topics_and_news("001232.SZ")
    assert topics == ["中游制造"]


def test_missing_events_db_still_uses_manual(monkeypatch, tmp_path):
    monkeypatch.setattr(router, "EVENTS_DB", tmp_path / "missing.db")
    monkeypatch.setattr(router, "_get_manual_topics", lambda ts_code: ["PCB概念"])
    assert router._get_topics_and_news("001232.SZ") == (["PCB概念"], "")


def test_fallback_topics_ranked_by_event_title(monkeypatch, tmp_path):
    """events 无有效 layer 时用同花顺兜底，并按事件标题把命中的概念提前。"""
    db = tmp_path / "events.db"
    _events_db(db, [
        ("605058.SH", "PCB覆铜板电子布涨价链延续", "2026-09-28", 3.0, 0, "** **", "m1", "m1"),
    ])
    monkeypatch.setattr(router, "EVENTS_DB", db)
    monkeypatch.setattr(router, "_get_manual_topics", lambda ts_code: [])

    from app.board import concepts

    monkeypatch.setattr(
        concepts,
        "load_fallback_topics",
        lambda codes: {"605058.SH": ["商业航天", "毫米波雷达", "PCB概念", "汽车电子"]},
    )

    topics, _ = router._get_topics_and_news("605058.SH")
    assert topics[:3] == ["PCB概念", "商业航天", "毫米波雷达"]
