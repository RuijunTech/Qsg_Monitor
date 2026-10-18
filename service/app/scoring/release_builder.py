"""不可变 release 构建（P2-06）。

产物（设计 §4.1）：

```text
releases/factor/<factor_release_id>/factor-manifest.json + <factor_name>.so × 8
releases/score/<score_release_id>/score-manifest.json   + limit_up.pyz
releases/combined/<release_id>/release.json             # 绑定两份 manifest
```

因子/打分单独构建时**不写** `releases` 表（该表一行代表一个 combined release）；
`combine_releases()` 才落库并封存目录。所有文件按 SHA-256 去重校验，
目录封存后只读（`layout.seal_tree`）。
"""

from __future__ import annotations

import hashlib
import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping, Optional

from . import layout, releases
from .contracts import (
    DEFAULT_MODEL_PATH,
    DEFAULT_SCORE_ENTRY,
    FACTOR_NAMES,
    FACTOR_SCHEMA_VERSION,
    SCORE_INPUT_SCHEMA_VERSION,
    SCORE_OUTPUT_SCHEMA_VERSION,
)

FACTOR_MANIFEST_FILE = "factor-manifest.json"
SCORE_MANIFEST_FILE = "score-manifest.json"
PYZ_FILE = "limit_up.pyz"
ARCHITECTURE = "x86_64"


class ReleaseBuildError(layout.LayoutError):
    """构建失败（缺文件/哈希不符/重名/路径非法）。"""


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{datetime.now(timezone.utc).microsecond // 1000:03d}Z"
    )


def sha256_file(path: str | Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_verified(source: Path, target: Path) -> str:
    if not source.is_file():
        raise ReleaseBuildError(f"源文件不存在：{source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    shutil.copyfile(source, tmp)
    digest = sha256_file(tmp)
    tmp.replace(target)
    return digest


@dataclass(frozen=True)
class BuiltRelease:
    manifest: object
    directory: Path

    @property
    def manifest_path(self) -> Path:
        return self.directory / (
            FACTOR_MANIFEST_FILE
            if isinstance(self.manifest, releases.FactorManifest)
            else SCORE_MANIFEST_FILE
        )


def build_factor_release(
    files: Mapping[str, str | Path],
    *,
    factor_release_id: Optional[str] = None,
    created_at: Optional[str] = None,
) -> BuiltRelease:
    """按 8 个因子名构建因子 release 目录并写 manifest。"""
    missing = [name for name in FACTOR_NAMES if name not in files]
    extra = [name for name in files if name not in FACTOR_NAMES]
    if missing or extra:
        raise ReleaseBuildError(f"因子集合不匹配：缺少 {missing}，多出 {extra}")

    release_id = factor_release_id or str(uuid.uuid4())
    try:
        directory = layout.release_dir("factor", release_id)
    except layout.LayoutError as exc:
        raise ReleaseBuildError(str(exc)) from exc
    if directory.exists():
        raise ReleaseBuildError(f"release 已存在（不可覆盖）：{release_id}")
    directory.mkdir(parents=True)

    entries = []
    for name in FACTOR_NAMES:
        source = Path(files[name])
        target = directory / f"{name}.so"
        digest = _copy_verified(source, target)
        entries.append(
            releases.FactorFile(name=name, file=target.name, sha256=digest, abi_version=1)
        )

    manifest = releases.FactorManifest(
        factor_release_id=release_id,
        factor_schema_version=FACTOR_SCHEMA_VERSION,
        abi_version=1,
        architecture=ARCHITECTURE,
        factors=tuple(entries),
        created_at=created_at or _now(),
    )
    releases.dump_json(manifest.to_dict(), directory / FACTOR_MANIFEST_FILE)
    layout.seal_tree(directory)
    return BuiltRelease(manifest=manifest, directory=directory)


def build_score_release(
    pyz_path: str | Path,
    *,
    score_release_id: Optional[str] = None,
    algorithm_version: str = "1",
    entry: str = DEFAULT_SCORE_ENTRY,
    model_path: str = DEFAULT_MODEL_PATH,
    created_at: Optional[str] = None,
) -> BuiltRelease:
    source = Path(pyz_path)
    if source.suffix != ".pyz":
        raise ReleaseBuildError(f"打分构件必须是 .pyz：{source}")
    release_id = score_release_id or str(uuid.uuid4())
    try:
        directory = layout.release_dir("score", release_id)
    except layout.LayoutError as exc:
        raise ReleaseBuildError(str(exc)) from exc
    if directory.exists():
        raise ReleaseBuildError(f"release 已存在（不可覆盖）：{release_id}")
    directory.mkdir(parents=True)

    digest = _copy_verified(source, directory / PYZ_FILE)
    manifest = releases.ScoreManifest(
        score_release_id=release_id,
        pyz_file=PYZ_FILE,
        score_sha256=digest,
        entry=entry,
        model_path=model_path,
        score_input_schema_version=SCORE_INPUT_SCHEMA_VERSION,
        score_output_schema_version=SCORE_OUTPUT_SCHEMA_VERSION,
        algorithm_version=algorithm_version,
        created_at=created_at or _now(),
    )
    releases.dump_json(manifest.to_dict(), directory / SCORE_MANIFEST_FILE)
    layout.seal_tree(directory)
    return BuiltRelease(manifest=manifest, directory=directory)


def combine_releases(
    conn: sqlite3.Connection,
    factor: releases.FactorManifest,
    score: releases.ScoreManifest,
    *,
    created_by: str,
    release_id: Optional[str] = None,
    created_at: Optional[str] = None,
) -> releases.CombinedRelease:
    """绑定因子/打分 release，写 `release.json` 并登记 `releases`。"""
    if not created_by.strip():
        raise ReleaseBuildError("created_by 不能为空")
    combined = releases.CombinedRelease(
        release_id=release_id or str(uuid.uuid4()),
        factor_release_id=factor.factor_release_id,
        score_release_id=score.score_release_id,
        factor_schema_version=factor.factor_schema_version,
        score_input_schema_version=score.score_input_schema_version,
        score_output_schema_version=score.score_output_schema_version,
        created_by=created_by,
        created_at=created_at or _now(),
    )
    errors = releases.check_release_binding(combined, factor, score)
    if errors:
        raise ReleaseBuildError("；".join(errors))

    try:
        directory = layout.combined_release_dir(combined.release_id)
    except layout.LayoutError as exc:
        raise ReleaseBuildError(str(exc)) from exc
    if directory.exists():
        raise ReleaseBuildError(f"combined release 已存在：{combined.release_id}")
    directory.mkdir(parents=True)
    releases.dump_json(combined.to_dict(), directory / layout.RELEASE_MANIFEST_NAME)

    with conn:
        conn.execute(
            """INSERT INTO releases
               (release_id, factor_release_id, score_release_id,
                factor_schema_version, score_input_schema_version,
                score_output_schema_version, manifest_path, status, created_by)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'READY', ?)""",
            (
                combined.release_id,
                factor.factor_release_id,
                score.score_release_id,
                factor.factor_schema_version,
                score.score_input_schema_version,
                score.score_output_schema_version,
                str(directory / layout.RELEASE_MANIFEST_NAME),
                created_by,
            ),
        )
    layout.seal_tree(directory)
    return combined


def verify_release_files(
    factor: releases.FactorManifest,
    score: releases.ScoreManifest,
) -> list[str]:
    """启动时校验现场文件与 manifest 哈希（§12.2 第 3 步）。"""
    errors: list[str] = []
    factor_dir = layout.release_dir("factor", factor.factor_release_id)
    for entry in factor.factors:
        path = factor_dir / entry.file
        if not path.is_file():
            errors.append(f"缺少因子文件：{path}")
        elif sha256_file(path) != entry.sha256:
            errors.append(f"因子文件哈希不符：{path}")
    score_path = layout.release_dir("score", score.score_release_id) / score.pyz_file
    if not score_path.is_file():
        errors.append(f"缺少打分构件：{score_path}")
    elif sha256_file(score_path) != score.score_sha256:
        errors.append(f"打分构件哈希不符：{score_path}")
    return errors


def release_signal_paths(factor: releases.FactorManifest) -> list[Path]:
    directory = layout.release_dir("factor", factor.factor_release_id)
    return [directory / entry.file for entry in factor.factors]
