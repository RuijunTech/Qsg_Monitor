"""P4-07：`QSG_SCORING_RUNTIME` 灰度开关关闭旧进程内打分。"""

from app.quote.signal_ingest import (
    QSG_SCORE_ENABLED,
    QSG_SCORING_RUNTIME,
    SignalIngestManager,
    resolve_scoring_runtime,
)


def test_default_keeps_legacy():
    assert QSG_SCORING_RUNTIME == "in_process"
    assert QSG_SCORE_ENABLED is True


def test_runner_disables_legacy():
    mode, enabled = resolve_scoring_runtime("runner", "1")
    assert mode == "runner"
    assert enabled is False
    assert SignalIngestManager is not None


def test_in_process_honours_kill_switch():
    assert resolve_scoring_runtime("in_process", "0") == ("in_process", False)
    assert resolve_scoring_runtime("in_process", "true") == ("in_process", True)


def test_unknown_mode_falls_back():
    assert resolve_scoring_runtime("bogus", "1") == ("in_process", True)


def test_env_trims_and_casefolds():
    assert resolve_scoring_runtime("  RUNNER ", "1") == ("runner", False)
