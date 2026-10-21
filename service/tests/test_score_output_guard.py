"""分数段框架级防御（Q5②）：非有限输出值拒绝写入。

为什么在框架层兜：NaN 落 SQLite 会静默变 NULL（看板表现为"没出分"），Inf 会让
`seal_prob < 阈值` 恒假从而绕过看板准入门槛——两个都比"缺一条分"难排查。
"""

import math

import pytest

from app.scoring.score_segment_v2 import ScoreWriterV2, SegmentV2Error, create_segment


@pytest.fixture
def writer(tmp_path):
    seg = tmp_path / "scores"
    create_segment(seg, capacity=16)
    w = ScoreWriterV2(seg)
    yield w
    w.close()


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_output_rejected(writer, bad):
    with pytest.raises(SegmentV2Error, match="非有限输出值"):
        writer.append(
            trade_date=20261021, ts_code="600001.SH", model_id="m",
            model_version="v1", outputs=(("score", bad),),
        )


def test_finite_output_accepted(writer):
    writer.append(
        trade_date=20261021, ts_code="600001.SH", model_id="m",
        model_version="v1", outputs=(("score", -0.25),),
    )
    assert writer.frames_written == 1
    assert math.isfinite(-0.25)
