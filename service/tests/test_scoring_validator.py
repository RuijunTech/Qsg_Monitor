"""P2-04：Rust 校验 bin 的 Python 封装（ELF/符号/ABI/哈希）。"""

import hashlib
import shutil

import pytest

from app.scoring import validator
from fixtures.scoring.build_fixtures import build_factor_so

pytestmark = pytest.mark.skipif(
    shutil.which("cc") is None and shutil.which("gcc") is None,
    reason="需要 C 编译器",
)


def _binary_or_skip():
    try:
        return validator.find_validator_binary()
    except validator.ValidatorUnavailable as exc:
        pytest.skip(str(exc))


def test_real_abi_so_passes(tmp_path):
    _binary_or_skip()
    so = build_factor_so(
        tmp_path / "liblimit_up_time_signal.so",
        "limit_up_time",
        abi_symbols=True,
        hlib_abi_version=1,
    )
    sha = hashlib.sha256(so.read_bytes()).hexdigest()
    result = validator.validate_factor_file(so, expected_sha256=sha, expected_abi=1)
    assert result.ok, result.errors
    assert result.architecture == "x86_64"
    assert result.missing_symbols == ()
    assert result.abi_symbol_present is True
    assert result.sha256 == sha
    assert result.raw["elf_class"] == "ELF64"


def test_probe_so_missing_symbols(tmp_path):
    _binary_or_skip()
    so = build_factor_so(tmp_path / "probe.so", "limit_up_time")
    result = validator.validate_factor_file(so)
    assert result.ok is False
    assert set(result.missing_symbols) == {
        "create_signal_factory",
        "factory_create_signal",
        "destroy_signal_factory",
        "destroy_signal",
    }
    assert any("缺少导出符号" in e for e in result.errors)


def test_sha_mismatch_fails(tmp_path):
    _binary_or_skip()
    so = build_factor_so(tmp_path / "liblimit_up_time_signal.so", "limit_up_time", abi_symbols=True)
    result = validator.validate_factor_file(so, expected_sha256="0" * 64)
    assert result.ok is False
    assert any("sha256 不一致" in e for e in result.errors)


def test_non_elf_rejected(tmp_path):
    _binary_or_skip()
    fake = tmp_path / "fake.so"
    fake.write_bytes(b"#!/bin/sh\necho hi\n")
    result = validator.validate_factor_file(fake)
    assert result.ok is False
    assert any("ELF" in e for e in result.errors)


def test_call_abi_checks_runtime_version(tmp_path):
    _binary_or_skip()
    so = build_factor_so(
        tmp_path / "old.so", "limit_up_time", abi_symbols=True, hlib_abi_version=1
    )
    ok = validator.validate_factor_file(so, expected_abi=1, call_abi=True)
    assert ok.ok, ok.errors
    assert ok.runtime_abi_version == 1

    bad = validator.validate_factor_file(so, expected_abi=2, call_abi=True)
    assert bad.ok is False
    assert any("ABI 版本不兼容" in e for e in bad.errors)


def test_call_abi_without_symbol_fails(tmp_path):
    _binary_or_skip()
    so = build_factor_so(
        tmp_path / "noabi.so", "limit_up_time", abi_symbols=True, hlib_abi_version=None
    )
    result = validator.validate_factor_file(so, call_abi=True)
    assert result.ok is False
    assert result.abi_symbol_present is False


def test_missing_file_result(tmp_path):
    result = validator.validate_factor_file(tmp_path / "nope.so")
    assert result.ok is False
    assert any("文件不存在" in e for e in result.errors)


def test_require_valid_raises(tmp_path):
    _binary_or_skip()
    so = build_factor_so(tmp_path / "probe.so", "limit_up_time")
    with pytest.raises(validator.FactorValidationFailed) as exc:
        validator.require_valid_factor(so)
    assert exc.value.result.missing_symbols


def test_unavailable_binary_raises(tmp_path):
    with pytest.raises(validator.ValidatorUnavailable):
        validator.find_validator_binary(tmp_path / "nope")
