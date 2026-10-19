"""概念/题材占位符清洗（上游 events.db.layer）。"""

import pytest

from app.topics import normalize_topic


@pytest.mark.parametrize(
    "value",
    ["** **", "***", "＊ ＊", "* * *", "", "   ", None, "-", "—", "/", "NULL", "none", "n/a"],
)
def test_placeholder_is_missing(value):
    assert normalize_topic(value) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [("PCB概念", "PCB概念"), (" 半导体 ", "半导体"), ("ST摘帽", "ST摘帽"), ("PCB覆铜板电子布涨价链", "PCB覆铜板电子布涨价链")],
)
def test_normal_topic_is_kept(value, expected):
    assert normalize_topic(value) == expected
