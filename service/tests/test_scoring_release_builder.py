"""P2-06：不可变 release 构建、manifest 落盘、绑定与哈希校验。"""

import json

import pytest

from app.scoring import layout, release_builder, releases
from app.scoring.contracts import FACTOR_NAMES
from fixtures.scoring.build_fixtures import build_factor_so, build_score_pyz


@pytest.fixture(autouse=True)
def _runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def _factor_files(tmp_path):
    return {name: build_factor_so(tmp_path / f"{name}.so", name) for name in FACTOR_NAMES}


def test_build_factor_release(tmp_path):
    built = release_builder.build_factor_release(_factor_files(tmp_path))
    manifest = built.manifest
    assert isinstance(manifest, releases.FactorManifest)
    assert manifest.factor_names == FACTOR_NAMES
    assert built.manifest_path.is_file()
    assert layout.is_sealed(built.directory)
    reloaded = releases.load_factor_manifest(built.manifest_path)
    assert reloaded.sha256_by_name() == manifest.sha256_by_name()


def test_missing_or_extra_factor_rejected(tmp_path):
    files = _factor_files(tmp_path)
    del files[FACTOR_NAMES[0]]
    with pytest.raises(release_builder.ReleaseBuildError):
        release_builder.build_factor_release(files)
    files = _factor_files(tmp_path)
    files["not_a_factor"] = build_factor_so(tmp_path / "x.so", "not_a_factor")
    with pytest.raises(release_builder.ReleaseBuildError):
        release_builder.build_factor_release(files)


def test_release_id_not_overwritten(tmp_path):
    files = _factor_files(tmp_path)
    built = release_builder.build_factor_release(files, factor_release_id="11111111-1111-4111-8111-111111111111")
    with pytest.raises(release_builder.ReleaseBuildError):
        release_builder.build_factor_release(
            files, factor_release_id="11111111-1111-4111-8111-111111111111"
        )
    assert built.directory.exists()


def test_build_score_release(tmp_path):
    pyz = build_score_pyz(tmp_path / "limit_up.pyz", mode="ok")
    built = release_builder.build_score_release(pyz)
    manifest = built.manifest
    assert manifest.score_sha256 == release_builder.sha256_file(pyz)
    assert built.directory / "limit_up.pyz"
    assert layout.is_sealed(built.directory)
    reloaded = releases.load_score_manifest(built.manifest_path)
    assert reloaded.score_sha256 == manifest.score_sha256


def test_score_release_requires_pyz(tmp_path):
    other = tmp_path / "x.zip"
    other.write_bytes(b"x")
    with pytest.raises(release_builder.ReleaseBuildError):
        release_builder.build_score_release(other)


def test_combine_and_register(tmp_path, control_conn):
    factor = release_builder.build_factor_release(_factor_files(tmp_path)).manifest
    score = release_builder.build_score_release(
        build_score_pyz(tmp_path / "limit_up.pyz", mode="ok")
    ).manifest
    combined = release_builder.combine_releases(
        control_conn, factor, score, created_by="alice"
    )
    row = control_conn.execute(
        "SELECT * FROM releases WHERE release_id = ?", (combined.release_id,)
    ).fetchone()
    assert row["factor_release_id"] == factor.factor_release_id
    assert row["score_release_id"] == score.score_release_id
    assert row["status"] == "READY"
    manifest_path = layout.combined_release_dir(combined.release_id) / "release.json"
    payload = json.loads(manifest_path.read_text())
    assert payload["release_id"] == combined.release_id
    assert layout.is_sealed(layout.combined_release_dir(combined.release_id))


def test_binding_mismatch_rejected(tmp_path, control_conn):
    factor = release_builder.build_factor_release(_factor_files(tmp_path)).manifest
    score = release_builder.build_score_release(
        build_score_pyz(tmp_path / "limit_up.pyz", mode="ok")
    ).manifest
    with pytest.raises(release_builder.ReleaseBuildError):
        release_builder.combine_releases(
            control_conn, factor, score, created_by="alice", release_id="bad/../id"
        )


def test_verify_release_files_detects_tamper(tmp_path):
    factor = release_builder.build_factor_release(_factor_files(tmp_path)).manifest
    score = release_builder.build_score_release(
        build_score_pyz(tmp_path / "limit_up.pyz", mode="ok")
    ).manifest
    assert release_builder.verify_release_files(factor, score) == []
    target = release_builder.release_signal_paths(factor)[0]
    layout.unseal_tree(target.parent.parent)
    target.write_bytes(b"tampered")
    errors = release_builder.verify_release_files(factor, score)
    assert any("哈希不符" in e for e in errors)
    assert len(release_builder.release_signal_paths(factor)) == len(FACTOR_NAMES)
