"""P4-04：候选结果内存验证区（聚合、隔离、窗口）。"""

import pytest

from app.scoring import verification as v
from app.scoring.verification import CandidateVerifier, RoundMetrics, metrics_from_frames


def _round(**kwargs):
    defaults = dict(
        input_count=100,
        output_count=10,
        missing_ratio=0.0,
        invalid_output_ratio=0.0,
        latencies_ms=[100.0],
        freshness_ms=1000.0,
        started_at=0.0,
        finished_at=1.0,
    )
    defaults.update(kwargs)
    return RoundMetrics(**defaults)


def test_p95_and_consecutive_nonempty():
    verifier = CandidateVerifier()
    verifier.add_round(_round(latencies_ms=[1, 2, 3, 4, 5]))
    verifier.add_round(_round(output_count=0, latencies_ms=[5.0]))
    verifier.add_round(_round(output_count=7, latencies_ms=[5.0]))
    verifier.add_round(_round(output_count=9, latencies_ms=[5.0]))
    assert verifier.round_count == 4
    assert verifier.consecutive_nonempty() == 2
    assert verifier.p95_latency_ms() == pytest.approx(5.0)


def test_missing_ratio_is_max_not_average():
    verifier = CandidateVerifier()
    verifier.add_round(_round(missing_ratio=0.01))
    verifier.add_round(_round(missing_ratio=0.04))
    assert verifier.missing_ratio() == pytest.approx(0.04)


def test_metrics_from_frames_input_counts():
    metrics = metrics_from_frames(
        [1, 2, 3], input_count=100, missing_values=2, expected_values=100, invalid_outputs=1
    )
    assert metrics.output_count == 3
    assert metrics.missing_ratio == pytest.approx(0.02)
    assert metrics.invalid_output_ratio == pytest.approx(1 / 3)


def test_invalid_metrics_rejected():
    verifier = CandidateVerifier()
    with pytest.raises(v.VerificationError):
        verifier.add_round(_round(missing_ratio=-0.1))
    with pytest.raises(v.VerificationError):
        verifier.add_round(_round(output_count=-1))


def test_window_exceeded():
    verifier = CandidateVerifier(window_max_s=30)
    verifier.add_round(_round(started_at=100.0, finished_at=101.0))
    assert verifier.window_exceeded is False
    verifier.add_round(_round(started_at=130.0, finished_at=140.0))
    assert verifier.window_exceeded is True


def test_candidate_metrics_never_write_official_table(control_conn):
    verifier = CandidateVerifier()
    for _ in range(3):
        verifier.add_round(_round())
    outcome = v.evaluate(verifier)
    assert outcome.passed is True
    # 验证区只产生内存结果；正式表在本测试库里根本不存在
    tables = {r["name"] for r in control_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    )}
    assert "strategy_score" not in tables
