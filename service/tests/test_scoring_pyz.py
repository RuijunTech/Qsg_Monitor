"""P2-05：`.pyz` 解压与一次性子进程校验。"""

import hashlib
import io
import time
import zipfile

import pytest

from app.scoring import pyz
from fixtures.scoring.build_fixtures import build_score_pyz


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture(autouse=True)
def _runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def test_extract_and_reuse(tmp_path):
    pyz_path = build_score_pyz(tmp_path / "limit_up.pyz", mode="ok")
    sha = _sha(pyz_path)
    expanded = pyz.extract_pyz(pyz_path, sha)
    assert (expanded / "__main__.py").is_file()
    assert (expanded / "limit_up" / "__init__.py").is_file()
    assert (expanded / pyz.EXTRACT_MARKER).read_text().strip() == sha
    # 幂等：再次调用不重复解压
    again = pyz.extract_pyz(pyz_path, sha)
    assert again == expanded


def test_extract_rejects_traversal(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("__main__.py", "")
        zf.writestr("../evil.py", "")
    bad = tmp_path / "bad.pyz"
    bad.write_bytes(buf.getvalue())
    with pytest.raises(pyz.PyzInvalid):
        pyz.extract_pyz(bad, "a" * 64)


def test_extract_missing_file(tmp_path):
    with pytest.raises(pyz.PyzInvalid):
        pyz.extract_pyz(tmp_path / "nope.pyz", "a" * 64)


def test_validate_ok_mode(tmp_path):
    pyz_path = build_score_pyz(tmp_path / "limit_up.pyz", mode="ok")
    expanded = pyz.extract_pyz(pyz_path, _sha(pyz_path))
    result = pyz.validate_pyz(expanded)
    assert result.ok, result.errors
    assert result.output_rows == 2
    assert "prob_limit_close" in result.output_columns
    assert result.contract["input_schema_version"] == 4


def test_validate_empty_output_fails(tmp_path):
    pyz_path = build_score_pyz(tmp_path / "limit_up.pyz", mode="empty")
    expanded = pyz.extract_pyz(pyz_path, _sha(pyz_path))
    result = pyz.validate_pyz(expanded)
    assert result.ok is False
    assert any("输出为空" in e for e in result.errors)


def test_validate_crash_fails(tmp_path):
    pyz_path = build_score_pyz(tmp_path / "limit_up.pyz", mode="crash")
    expanded = pyz.extract_pyz(pyz_path, _sha(pyz_path))
    result = pyz.validate_pyz(expanded)
    assert result.ok is False
    assert any("predict()" in e for e in result.errors)


def test_validate_bad_entry_fails(tmp_path):
    pyz_path = build_score_pyz(tmp_path / "limit_up.pyz", mode="bad_entry")
    expanded = pyz.extract_pyz(pyz_path, _sha(pyz_path))
    result = pyz.validate_pyz(expanded)
    assert result.ok is False
    assert any("load_model" in e for e in result.errors)


def test_validate_missing_model_fails(tmp_path):
    pyz_path = build_score_pyz(tmp_path / "limit_up.pyz", mode="no_model")
    expanded = pyz.extract_pyz(pyz_path, _sha(pyz_path))
    result = pyz.validate_pyz(expanded)
    assert result.ok is False
    assert any("load_model" in e for e in result.errors)


def test_validate_incomplete_expanded(tmp_path):
    result = pyz.validate_pyz(tmp_path / "empty")
    assert result.ok is False
    assert any("expanded" in e for e in result.errors)


def test_require_valid_raises(tmp_path):
    pyz_path = build_score_pyz(tmp_path / "limit_up.pyz", mode="empty")
    expanded = pyz.extract_pyz(pyz_path, _sha(pyz_path))
    with pytest.raises(pyz.PyzError):
        pyz.require_valid_pyz(expanded)


def test_parse_probe_output_takes_last_json():
    stdout = 'noise\n{"ok": false, "errors": ["x"]}\n{"ok": true, "errors": []}\n'
    assert pyz.parse_probe_output(stdout)["ok"] is True
    with pytest.raises(pyz.PyzError):
        pyz.parse_probe_output("no json here")
