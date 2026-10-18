"""测试夹具构造（任务 P2-01）。"""

import ctypes
import hashlib
import json
import shutil
import subprocess
import sys

import pytest

from fixtures.scoring.build_fixtures import (
    SCORE_MODES,
    build_factor_so,
    build_score_pyz,
    sha256_file,
)

_HAS_CC = any(shutil.which(c) for c in ("cc", "gcc", "clang"))


def _run_pyz(pyz, *args):
    return subprocess.run(
        [sys.executable, str(pyz), *args], capture_output=True, text=True
    )


@pytest.mark.skipif(not _HAS_CC, reason="需要 C 编译器构造因子夹具")
def test_factor_so_exports_probe_symbols(tmp_path):
    so = build_factor_so(tmp_path / "liblimit_up_time_signal.so", "limit_up_time", value=0.25)
    lib = ctypes.CDLL(str(so))
    lib.qsg_factor_name.restype = ctypes.c_char_p
    lib.qsg_abi_version.restype = ctypes.c_char_p
    lib.qsg_fixture_output.restype = ctypes.c_double

    assert lib.qsg_factor_name() == b"limit_up_time"
    assert lib.qsg_abi_version() == b"1"
    assert lib.qsg_fixture_output() == 0.25


@pytest.mark.skipif(not _HAS_CC, reason="需要 C 编译器构造因子夹具")
def test_factor_so_abi_version_is_configurable(tmp_path):
    so = build_factor_so(tmp_path / "libx.so", "limit_up_jump", abi_version=2)
    lib = ctypes.CDLL(str(so))
    lib.qsg_abi_version.restype = ctypes.c_char_p
    assert lib.qsg_abi_version() == b"2"


def test_score_pyz_is_deterministic(tmp_path):
    first = build_score_pyz(tmp_path / "a" / "fixture.pyz")
    second = build_score_pyz(tmp_path / "b" / "fixture.pyz")
    assert sha256_file(first) == sha256_file(second)
    assert sha256_file(first) == hashlib.sha256(first.read_bytes()).hexdigest()


def test_score_pyz_ok_mode_predicts_rows(tmp_path):
    pyz = build_score_pyz(tmp_path / "fixture.pyz")
    result = _run_pyz(pyz, "--demo-rows", "3")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["rows"] == 3
    assert payload["columns"] == ["prob_limit_close", "next_open_to_limit_rank"]
    assert payload["scores"] == pytest.approx([0.5, 0.51, 0.52])


def test_score_pyz_validate_only_reports_contract(tmp_path):
    pyz = build_score_pyz(tmp_path / "fixture.pyz")
    result = _run_pyz(pyz, "--validate-only")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["contract"]["output_schema_version"] == 1
    assert payload["contract"]["outputs"] == [
        "prob_limit_close",
        "next_open_to_limit_rank",
    ]


def test_score_pyz_empty_mode_returns_no_rows(tmp_path):
    pyz = build_score_pyz(tmp_path / "fixture.pyz", mode="empty")
    result = _run_pyz(pyz)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["rows"] == 0


def test_score_pyz_crash_mode_fails(tmp_path):
    pyz = build_score_pyz(tmp_path / "fixture.pyz", mode="crash")
    result = _run_pyz(pyz)
    assert result.returncode != 0
    assert "fixture predict crash" in result.stderr


def test_score_pyz_bad_entry_has_no_load_model(tmp_path):
    pyz = build_score_pyz(tmp_path / "fixture.pyz", mode="bad_entry")
    result = _run_pyz(pyz, "--validate-only")
    assert result.returncode != 0
    assert "load_model" in result.stderr


def test_score_pyz_no_model_dir_fails(tmp_path):
    pyz = build_score_pyz(tmp_path / "fixture.pyz", mode="no_model")
    result = _run_pyz(pyz, "--validate-only")
    assert result.returncode != 0
    assert "缺少模型目录" in result.stderr


def test_unknown_mode_rejected(tmp_path):
    with pytest.raises(ValueError):
        build_score_pyz(tmp_path / "fixture.pyz", mode="nope")
    assert "nope" not in SCORE_MODES
