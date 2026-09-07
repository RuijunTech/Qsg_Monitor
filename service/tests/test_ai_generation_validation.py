"""表达式静态校验器测试。"""

import pytest

from app.ai_generation.catalog import MetadataCatalog
from app.ai_generation.validation import ExpressionValidationError, ExpressionValidator


@pytest.fixture
def validator():
    return ExpressionValidator(MetadataCatalog())


def test_valid_signal(validator):
    validator.validate_signal(
        "c / p - 1", {"c": "close", "p": "prev_close"},
        [{"name": "close"}, {"name": "prev_close"}],
    )


def test_valid_comparison(validator):
    validator.validate_signal(
        "c / p - 1 >= 0.08 and abs(v) > 0", {"c": "close", "p": "prev_close", "v": "volume"}, []
    )


def test_unknown_variable(validator):
    with pytest.raises(ExpressionValidationError):
        validator.validate_signal("x + 1", {"c": "close"}, [])


def test_unknown_field(validator):
    with pytest.raises(ExpressionValidationError):
        validator.validate_signal("c + 1", {"c": "nonexistent_field"}, [])


def test_disallowed_call(validator):
    with pytest.raises(ExpressionValidationError):
        validator.validate_signal("__import__('os')", {}, [])


def test_disallowed_attribute(validator):
    with pytest.raises(ExpressionValidationError):
        validator.validate_signal("c.__class__", {"c": "close"}, [])


def test_syntax_error(validator):
    with pytest.raises(ExpressionValidationError):
        validator.validate_signal("c + ", {"c": "close"}, [])


def test_valid_strategy(validator):
    validator.validate_strategy(
        "0.6 * a + 0.4 * b",
        {"a": "pct_change", "b": "turnover_norm"},
        {"pct_change", "turnover_norm"},
    )


def test_strategy_unknown_signal(validator):
    with pytest.raises(ExpressionValidationError):
        validator.validate_strategy("a", {"a": "nope"}, {"pct_change"})
