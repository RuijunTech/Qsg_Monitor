"""P4-05：阈值判定与 `validation_results` 落库。"""

import pytest

from app.scoring import verification as v, workflow
from app.scoring.verification import CandidateVerifier, RoundMetrics

TASK = "22222222-2222-4222-8222-222222222222"
REL = "11111111-1111-4111-8111-111111111111"


def _round(**kwargs):
    defaults = dict(
        input_count=100,
        output_count=10,
        missing_ratio=0.0,
        invalid_output_ratio=0.0,
        latencies_ms=[100.0],
        freshness_ms=1000.0,
        cpu_ratio=0.2,
        memory_ratio=0.2,
        started_at=0.0,
        finished_at=1.0,
    )
    defaults.update(kwargs)
    return RoundMetrics(**defaults)


def _verifier(rounds=3, **kwargs):
    verifier = CandidateVerifier()
    for i in range(rounds):
        verifier.add_round(_round(started_at=float(i), finished_at=float(i) + 1, **kwargs))
    return verifier


def test_happy_path_passes():
    outcome = v.evaluate(_verifier())
    assert outcome.passed is True
    assert outcome.failures == []
    assert {c.name for c in outcome.checks} >= {
        "missing_ratio",
        "invalid_output_ratio",
        "p95_latency_ms",
        "cpu_ratio",
        "memory_ratio",
        "consecutive_nonempty",
    }


def test_missing_ratio_boundary():
    assert v.evaluate(_verifier(missing_ratio=0.05)).passed is True
    assert v.evaluate(_verifier(missing_ratio=0.0501)).passed is False


def test_invalid_output_boundary():
    assert v.evaluate(_verifier(invalid_output_ratio=0.01)).passed is True
    assert v.evaluate(_verifier(invalid_output_ratio=0.0101)).failures == ["invalid_output_ratio"]


def test_p95_latency_boundary():
    assert v.evaluate(_verifier(latencies_ms=[2000.0])).passed is True
    assert v.evaluate(_verifier(latencies_ms=[2000.1])).failures == ["p95_latency_ms"]


def test_resource_boundary():
    assert v.evaluate(_verifier(cpu_ratio=0.8)).passed is True
    assert v.evaluate(_verifier(cpu_ratio=0.81)).failures == ["cpu_ratio"]
    assert v.evaluate(_verifier(memory_ratio=0.81)).failures == ["memory_ratio"]


def test_requires_three_consecutive_nonempty_rounds():
    verifier = CandidateVerifier()
    verifier.add_round(_round(output_count=0))
    verifier.add_round(_round())
    verifier.add_round(_round())
    assert v.evaluate(verifier).failures == ["consecutive_nonempty"]
    verifier.add_round(_round())
    assert v.evaluate(verifier).passed is True


def test_freshness_skipped_after_hours():
    stale = _verifier(freshness_ms=99999.0)
    assert v.evaluate(stale).failures == ["freshness_ms"]
    assert v.evaluate(stale, after_hours=True).passed is True
    assert "freshness_ms" not in {c.name for c in v.evaluate(stale, after_hours=True).checks}


def test_window_exceeded_fails():
    verifier = CandidateVerifier(window_max_s=10)
    verifier.add_round(_round(started_at=0, finished_at=1))
    verifier.add_round(_round(started_at=100, finished_at=101))
    outcome = v.evaluate(verifier)
    assert outcome.window_exceeded is True
    assert outcome.passed is False


def test_empty_rounds_raise():
    with pytest.raises(v.VerificationError):
        v.evaluate(CandidateVerifier())


def test_record_outcome_only_judged_metrics(control_conn):
    task_id = workflow.create_task(
        control_conn,
        operation="upgrade",
        base_release_id=None,
        target_release_id=None,
        created_by="ops",
        task_id=TASK,
    )
    outcome = v.evaluate(_verifier(freshness_ms=99999.0), after_hours=True)
    count = v.record_outcome(
        control_conn,
        task_id=task_id,
        release_id=REL,
        outcome=outcome,
        observed_at="2026-10-18T01:00:00.000Z",
    )
    assert count == len(outcome.checks)
    rows = control_conn.execute(
        "SELECT metric_name, status FROM validation_results WHERE task_id = ?", (TASK,)
    ).fetchall()
    names = {r["metric_name"] for r in rows}
    assert "freshness_ms" not in names
    assert {r["status"] for r in rows} == {"PASS"}


def test_frame_invalid_uses_score_0_100_and_prob_0_1():
    from types import SimpleNamespace

    from app.scoring.handlers import _frame_invalid

    assert _frame_invalid(SimpleNamespace(score=50.0, seal_prob=0.7)) is False
    assert _frame_invalid(SimpleNamespace(score=100.0, seal_prob=1.0)) is False
    assert _frame_invalid(SimpleNamespace(score=100.1, seal_prob=0.7)) is True
    assert _frame_invalid(SimpleNamespace(score=50.0, seal_prob=1.1)) is True
    assert _frame_invalid(SimpleNamespace(score=float("nan"), seal_prob=0.7)) is True
