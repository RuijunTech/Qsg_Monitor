"""release manifest 结构与绑定校验（任务 P1-02）。"""

import copy
import json

import pytest

from app.scoring.contracts import FACTOR_NAMES, FACTOR_SCHEMA_VERSION
from app.scoring.releases import (
    COMBINED_RELEASE_SCHEMA,
    FACTOR_MANIFEST_SCHEMA,
    SCORE_MANIFEST_SCHEMA,
    ManifestError,
    check_release_binding,
    load_release_bundle,
    parse_combined_release,
    parse_factor_manifest,
    parse_score_manifest,
)

FACTOR_RELEASE_ID = "11111111-1111-4111-8111-111111111111"
SCORE_RELEASE_ID = "22222222-2222-4222-8222-222222222222"
RELEASE_ID = "33333333-3333-4333-8333-333333333333"
SHA = "a" * 64


def factor_manifest_dict() -> dict:
    return {
        "schema": FACTOR_MANIFEST_SCHEMA,
        "version": 1,
        "factor_release_id": FACTOR_RELEASE_ID,
        "factor_schema_version": FACTOR_SCHEMA_VERSION,
        "abi_version": 1,
        "architecture": "x86_64",
        "factors": [
            {
                "name": name,
                "file": f"lib{name}_signal.so",
                "sha256": f"{i:02x}" + "b" * 62,
                "abi_version": 1,
            }
            for i, name in enumerate(FACTOR_NAMES)
        ],
        "created_at": "2026-10-18T10:00:00+08:00",
    }


def score_manifest_dict() -> dict:
    return {
        "schema": SCORE_MANIFEST_SCHEMA,
        "version": 1,
        "score_release_id": SCORE_RELEASE_ID,
        "pyz_file": "limit_up.pyz",
        "score_sha256": SHA,
        "entry": "limit_up:load_model",
        "model_path": "model",
        "score_input_schema_version": FACTOR_SCHEMA_VERSION,
        "score_output_schema_version": 1,
        "algorithm_version": "limit-up-2026.10",
        "created_at": "2026-10-18T10:00:00+08:00",
    }


def combined_dict() -> dict:
    return {
        "release_id": RELEASE_ID,
        "factor_release_id": FACTOR_RELEASE_ID,
        "score_release_id": SCORE_RELEASE_ID,
        "factor_schema_version": FACTOR_SCHEMA_VERSION,
        "score_input_schema_version": FACTOR_SCHEMA_VERSION,
        "score_output_schema_version": 1,
        "created_by": "admin",
        "created_at": "2026-10-18T10:00:00+08:00",
    }


# ── 合法输入 ────────────────────────────────────────────────────────────────


def test_factor_manifest_roundtrip():
    data = factor_manifest_dict()
    manifest = parse_factor_manifest(data)
    assert manifest.factor_names == FACTOR_NAMES
    assert manifest.to_dict() == data
    assert manifest.sha256_by_name()[FACTOR_NAMES[0]].startswith("00")


def test_score_manifest_roundtrip():
    data = score_manifest_dict()
    assert parse_score_manifest(data).to_dict() == data


def test_combined_release_roundtrip():
    data = combined_dict()
    assert parse_combined_release(data).to_dict() == data


def test_load_bundle_from_disk(tmp_path):
    (tmp_path / "factor-manifest.json").write_text(
        json.dumps(factor_manifest_dict()), encoding="utf-8"
    )
    (tmp_path / "score-manifest.json").write_text(
        json.dumps(score_manifest_dict()), encoding="utf-8"
    )
    (tmp_path / "release.json").write_text(
        json.dumps(combined_dict()), encoding="utf-8"
    )
    release, factor, score = load_release_bundle(
        tmp_path / "factor-manifest.json",
        tmp_path / "score-manifest.json",
        tmp_path / "release.json",
    )
    assert release.release_id == RELEASE_ID
    assert factor.factor_release_id == FACTOR_RELEASE_ID
    assert score.score_release_id == SCORE_RELEASE_ID


# ── factor manifest 反例 ────────────────────────────────────────────────────


def test_unknown_top_level_key_rejected():
    data = factor_manifest_dict()
    data["extra"] = 1
    with pytest.raises(ManifestError) as exc:
        parse_factor_manifest(data)
    assert "$.extra: 未知字段" in exc.value.errors


def test_factor_order_must_match_contract():
    data = factor_manifest_dict()
    data["factors"] = list(reversed(data["factors"]))
    with pytest.raises(ManifestError) as exc:
        parse_factor_manifest(data)
    assert any("因子顺序不符" in e for e in exc.value.errors)


def test_partial_manifest_allowed_when_not_required():
    data = factor_manifest_dict()
    data["factors"] = data["factors"][:3]
    parse_factor_manifest(data, require_complete=False)  # 不抛异常
    with pytest.raises(ManifestError):
        parse_factor_manifest(data)


def test_unknown_factor_name_rejected():
    data = factor_manifest_dict()
    data["factors"][0]["name"] = "not_a_factor"
    with pytest.raises(ManifestError) as exc:
        parse_factor_manifest(data)
    assert any("不是契约内因子" in e for e in exc.value.errors)


def test_duplicate_factor_and_file_rejected():
    data = factor_manifest_dict()
    data["factors"][1]["name"] = data["factors"][0]["name"]
    data["factors"][1]["file"] = data["factors"][0]["file"]
    with pytest.raises(ManifestError) as exc:
        parse_factor_manifest(data)
    errors = "\n".join(exc.value.errors)
    assert "重复因子名" in errors
    assert "重复文件" in errors


def test_bad_sha256_rejected():
    data = factor_manifest_dict()
    data["factors"][0]["sha256"] = "XYZ"
    with pytest.raises(ManifestError) as exc:
        parse_factor_manifest(data)
    assert any("SHA-256" in e for e in exc.value.errors)


def test_absolute_or_traversal_file_rejected():
    for bad in ("/abs/lib.so", "../lib.so", "sub/../lib.so", "lib\\win.so"):
        data = factor_manifest_dict()
        data["factors"][0]["file"] = bad
        with pytest.raises(ManifestError, match="file"):
            parse_factor_manifest(data)


def test_factor_abi_must_match_manifest():
    data = factor_manifest_dict()
    data["factors"][0]["abi_version"] = 2
    with pytest.raises(ManifestError) as exc:
        parse_factor_manifest(data)
    assert any("abi_version" in e for e in exc.value.errors)


def test_factor_schema_version_must_be_current():
    data = factor_manifest_dict()
    data["factor_schema_version"] = 3
    with pytest.raises(ManifestError) as exc:
        parse_factor_manifest(data)
    assert any("factor_schema_version" in e for e in exc.value.errors)


def test_bad_release_uuid_rejected():
    data = factor_manifest_dict()
    data["factor_release_id"] = "not-a-uuid"
    with pytest.raises(ManifestError) as exc:
        parse_factor_manifest(data)
    assert "$.factor_release_id: 非法 UUID" in exc.value.errors[0]


# ── score / combined manifest 反例 ─────────────────────────────────────────


def test_score_pyz_must_end_with_pyz():
    data = score_manifest_dict()
    data["pyz_file"] = "limit_up.zip"
    with pytest.raises(ManifestError, match="pyz"):
        parse_score_manifest(data)


def test_score_entry_must_be_module_attr():
    data = score_manifest_dict()
    data["entry"] = "limit_up.load_model"
    with pytest.raises(ManifestError) as exc:
        parse_score_manifest(data)
    assert any("module:attribute" in e for e in exc.value.errors)


def test_score_model_path_traversal_rejected():
    data = score_manifest_dict()
    data["model_path"] = "../model"
    with pytest.raises(ManifestError) as exc:
        parse_score_manifest(data)
    assert any("model_path" in e for e in exc.value.errors)


def test_score_schema_versions_checked():
    data = score_manifest_dict()
    data["score_input_schema_version"] = 3
    data["score_output_schema_version"] = 2
    with pytest.raises(ManifestError) as exc:
        parse_score_manifest(data)
    errors = "\n".join(exc.value.errors)
    assert "score_input_schema_version" in errors
    assert "score_output_schema_version" in errors


def test_binding_mismatch_detected():
    release = parse_combined_release(combined_dict())
    factor = parse_factor_manifest(factor_manifest_dict())
    score = parse_score_manifest(score_manifest_dict())
    assert check_release_binding(release, factor, score) == []

    other = copy.deepcopy(combined_dict())
    other["factor_release_id"] = SCORE_RELEASE_ID
    errors = check_release_binding(parse_combined_release(other), factor, score)
    assert any("factor_release_id" in e for e in errors)


def test_bundle_load_rejects_binding_mismatch(tmp_path):
    combined = combined_dict()
    combined["score_release_id"] = FACTOR_RELEASE_ID
    (tmp_path / "factor-manifest.json").write_text(json.dumps(factor_manifest_dict()))
    (tmp_path / "score-manifest.json").write_text(json.dumps(score_manifest_dict()))
    (tmp_path / "release.json").write_text(json.dumps(combined))
    with pytest.raises(ManifestError) as exc:
        load_release_bundle(
            tmp_path / "factor-manifest.json",
            tmp_path / "score-manifest.json",
            tmp_path / "release.json",
        )
    assert any("score_release_id" in e for e in exc.value.errors)
