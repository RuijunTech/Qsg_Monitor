"""P2-07：runtime 目录布局、原子写、只读封存与路径越界防护。"""

import json
import os

import pytest

from app.scoring import layout


@pytest.fixture(autouse=True)
def _runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("QSG_SCORING_RUNTIME_DIR", str(tmp_path / "runtime"))


def test_release_dirs_per_kind():
    assert layout.release_dir("factor", "f1").parts[-3:] == ("releases", "factor", "f1")
    assert layout.release_dir("score", "s1").parts[-3:] == ("releases", "score", "s1")
    assert layout.combined_release_dir("r1").parts[-3:] == ("releases", "combined", "r1")
    with pytest.raises(layout.LayoutError):
        layout.release_dir("weird", "x")


def test_release_id_traversal_rejected():
    for bad in ("../evil", "a/b", ""):
        with pytest.raises(layout.LayoutError):
            layout.release_dir("factor", bad)


def test_sha_dirs():
    sha = "a" * 64
    assert layout.artifact_dir(sha).name == f"sha256-{sha}"
    assert layout.expanded_dir(sha).name == f"sha256-{sha}"
    with pytest.raises(layout.LayoutError):
        layout.expanded_dir("ABC")
    with pytest.raises(layout.LayoutError):
        layout.expanded_dir("a" * 63)


def test_write_and_read_json_atomic(tmp_path):
    target = layout.release_manifest_path("r1")
    layout.write_json(target, {"release_id": "r1", "ok": True})
    assert layout.read_json(target) == {"release_id": "r1", "ok": True}
    assert not target.with_name(target.name + ".tmp").exists()


def test_seal_and_unseal(tmp_path):
    root = layout.ensure_release_dirs("factor", "f1")
    (root / "limit_up_time").mkdir()
    (root / "limit_up_time" / "a.so").write_bytes(b"x")
    assert layout.is_sealed(root) is False
    layout.seal_tree(root)
    assert layout.is_sealed(root) is True
    with pytest.raises(PermissionError):
        (root / "limit_up_time" / "a.so").write_bytes(b"y")
    with pytest.raises(PermissionError):
        (root / "new.txt").write_text("z")
    layout.unseal_tree(root)
    assert layout.is_sealed(root) is False


def test_remove_tree_handles_sealed(tmp_path):
    root = layout.ensure_release_dirs("score", "s1")
    (root / "x").write_text("1")
    layout.seal_tree(root)
    layout.remove_tree(root)
    assert not root.exists()


def test_log_and_runner_paths():
    assert layout.log_path("task-1").name == "task-1.log"
    assert layout.runner_config_path("task-1").name == "runner-config.json"
    with pytest.raises(layout.LayoutError):
        layout.log_path("../escape")


def test_disk_usage(tmp_path):
    layout.ensure_dir(tmp_path / "runtime")
    info = layout.disk_usage()
    assert info["exists"] is True
    assert info["free_bytes"] > 0
    assert layout.disk_usage(tmp_path / "runtime" / "missing")["exists"] is False
