import pytest
from app.quote.codes import to_ts_code


@pytest.mark.parametrize("code,expected", [
    ("600000", "600000.SH"),
    ("603895", "603895.SH"),
    ("000001", "000001.SZ"),
    ("300750", "300750.SZ"),
    ("002594", "002594.SZ"),
    ("830799", "830799.BJ"),
    ("430047", "430047.BJ"),
])
def test_to_ts_code(code, expected):
    assert to_ts_code(code) == expected


def test_to_ts_code_rejects_bad_length():
    with pytest.raises(ValueError):
        to_ts_code("60000")
