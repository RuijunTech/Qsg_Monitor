"""真实 `limit_up.pyz` 的 Runner 侧集成测试（默认跳过）。

真实算法包约 100MB，不放进仓库；设置 `QSG_REAL_PYZ=/path/to/limit_up.pyz` 后运行：

    QSG_REAL_PYZ=/home/liuhong/download/limit_up.pyz \
      .venv/bin/python -m pytest tests/test_scoring_real_pyz.py -q
"""

import hashlib
import os
from pathlib import Path

import pytest

from app.runner.model_runtime import ModelRuntime
from app.scoring import pyz


def _real_pyz() -> Path | None:
    value = os.getenv("QSG_REAL_PYZ") or "/home/liuhong/download/limit_up.pyz"
    path = Path(value)
    return path if path.is_file() else None


@pytest.mark.skipif(_real_pyz() is None, reason="未提供真实 limit_up.pyz")
def test_real_pyz_load_and_predict(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))
    src = _real_pyz()
    assert src is not None
    digest = hashlib.sha256(src.read_bytes()).hexdigest()
    expanded = pyz.extract_pyz(src, digest)
    validation = pyz.validate_pyz(expanded, timeout=120)
    assert validation.ok, validation.errors
    assert validation.output_rows == 2
    runtime = ModelRuntime(expanded)
    contract = runtime.load()
    assert contract is not None
    # 真实模型声明 77 个工程特征；其中 12 个交叉特征由算法内部构造。
    assert len(runtime.columns) == 65
    row = {column: 0.0 for column in runtime.columns}
    row.update({"ts_code": "000001.SZ", "trade_date": 20261020})
    result = runtime.score([row])
    assert result.ok
    assert result.output_count == 1
    assert result.rows[0].ts_code == "000001.SZ"
    assert 0.0 <= result.rows[0].score <= 100.0
    assert 0.0 <= result.rows[0].seal_prob <= 1.0
    runtime.close()
