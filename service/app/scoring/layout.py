"""runtime 目录布局（设计 §4）。

```text
runtime/
├── staging/<upload_session_id>/{factor,score}/upload-manifest.json
├── releases/factor/<factor_release_id>/
├── releases/score/<score_release_id>/
├── releases/combined/<release_id>/release.json
├── artifacts/sha256-<hash>/
├── expanded/sha256-<hash>/
├── logs/<task_id>.log
├── runner/<task_id>/runner-config.json
├── segments/                     # 段元数据（审计用，真实段在 /dev/shm）
└── audit/audit-YYYY-MM-DD.jsonl  # 无任务审计事件（append-only）
```

所有路径都必须落在 runtime 根目录内（`assert_within_runtime`），拒绝 `..` 与
绝对路径拼接。`releases/` 一经生成即只读（`seal_release`）。
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path
from typing import Any, Optional

from .control_db import runtime_dir

STAGING = "staging"
RELEASES = "releases"
ARTIFACTS = "artifacts"
EXPANDED = "expanded"
LOGS = "logs"
RUNNER = "runner"
SEGMENTS = "segments"
AUDIT = "audit"

RELEASE_KINDS = ("factor", "score", "combined")

RELEASE_MANIFEST_NAME = "release.json"


class LayoutError(ValueError):
    """路径非法（越出 runtime 根目录/未知 release 类型）。"""


def _root() -> Path:
    return Path(runtime_dir())


def _checked(path: Path) -> Path:
    root = _root().resolve()
    resolved = path.resolve()
    if resolved != root and root not in resolved.parents:
        raise LayoutError(f"路径越出 runtime 根目录：{path}")
    return path


def staging_dir(upload_session_id: str) -> Path:
    return _checked(_root() / STAGING / upload_session_id)


def release_dir(kind: str, release_id: str) -> Path:
    if kind not in RELEASE_KINDS:
        raise LayoutError(f"未知 release 类型：{kind!r}")
    if not release_id or "/" in release_id or ".." in release_id:
        raise LayoutError(f"非法 release_id：{release_id!r}")
    return _checked(_root() / RELEASES / kind / release_id)


def combined_release_dir(release_id: str) -> Path:
    return release_dir("combined", release_id)


def release_manifest_path(release_id: str) -> Path:
    return combined_release_dir(release_id) / RELEASE_MANIFEST_NAME


def artifact_dir(sha256: str) -> Path:
    _validate_sha(sha256)
    return _checked(_root() / ARTIFACTS / f"sha256-{sha256}")


def expanded_dir(sha256: str) -> Path:
    _validate_sha(sha256)
    return _checked(_root() / EXPANDED / f"sha256-{sha256}")


def log_path(task_id: str) -> Path:
    _validate_id(task_id)
    return _checked(_root() / LOGS / f"{task_id}.log")


def runner_config_path(task_id: str) -> Path:
    _validate_id(task_id)
    return _checked(_root() / RUNNER / task_id / "runner-config.json")


def segment_metadata_dir() -> Path:
    return _checked(_root() / SEGMENTS)


def audit_dir() -> Path:
    return _checked(_root() / AUDIT)


def _validate_sha(sha256: str) -> None:
    if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256):
        raise LayoutError(f"非法 sha256：{sha256!r}")


def _validate_id(value: str) -> None:
    if not value or "/" in value or "\\" in value or ".." in value:
        raise LayoutError(f"非法标识：{value!r}")


def ensure_dir(path: Path) -> Path:
    _checked(path).mkdir(parents=True, exist_ok=True)
    return path


def ensure_release_dirs(kind: str, release_id: str) -> Path:
    root = release_dir(kind, release_id)
    ensure_dir(root)
    if kind == "combined":
        ensure_dir(root)
    return root


def write_json(path: Path, data: Any) -> Path:
    """原子写 JSON（同目录临时文件 + `os.replace`）。"""
    _checked(path)
    ensure_dir(path.parent)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def seal_tree(path: Path) -> None:
    """把目录树设为只读（文件 0444、目录 0555），release 从此不可改写。"""
    root = Path(path)
    for child in sorted(root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        mode = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
        if child.is_dir():
            mode |= stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        child.chmod(mode)
    root.chmod(stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)


def is_sealed(path: Path) -> bool:
    root = Path(path)
    if not root.exists():
        return False
    return not bool(root.stat().st_mode & stat.S_IWUSR)


def unseal_tree(path: Path) -> None:
    """仅用于清理/迁移（正常运行不应调用）。"""
    root = Path(path)
    root.chmod(0o755)
    for child in root.rglob("*"):
        child.chmod(0o755 if child.is_dir() else 0o644)


def remove_tree(path: Path) -> None:
    target = Path(path)
    if not target.exists():
        return
    if is_sealed(target):
        unseal_tree(target)
    shutil.rmtree(target, ignore_errors=True)


def disk_usage(path: Optional[Path] = None) -> dict:
    target = Path(path) if path is not None else _root()
    if not target.exists():
        return {"path": str(target), "exists": False}
    usage = shutil.disk_usage(target)
    return {
        "path": str(target),
        "exists": True,
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
    }
