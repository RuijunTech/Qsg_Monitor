"""release manifest 的结构与校验（设计 §3、§4）。

三类 JSON：

- factor manifest：一套完整因子 `.so` + 名称/顺序 + ABI + 哈希（`factor-manifest.json`）；
- score manifest：自包含 `.pyz` + 入口 + 模型目录 + 契约版本（`score-manifest.json`）；
- combined release：把两者绑定为不可变组合（`release.json`，设计 §3.3）。

校验只做**纯结构**判断（字段、类型、哈希格式、路径安全、版本一致性、因子顺序），
不做文件存在性/哈希复核——那是构建 release 与校验步骤（P2-04/P2-06）的职责。
所有错误都带字段路径，便于前端直接展示。
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

from .contracts import (
    FACTOR_MANIFEST_FORMAT_VERSION,
    FACTOR_NAMES,
    FACTOR_SCHEMA_VERSION,
    SCORE_INPUT_SCHEMA_VERSION,
    SCORE_MANIFEST_FORMAT_VERSION,
    SCORE_OUTPUT_SCHEMA_VERSION,
    check_factor_order,
)

FACTOR_MANIFEST_SCHEMA = "qsg.factor-manifest"
SCORE_MANIFEST_SCHEMA = "qsg.score-manifest"
COMBINED_RELEASE_SCHEMA = "qsg.release"

FACTOR_MANIFEST_FILENAME = "factor-manifest.json"
SCORE_MANIFEST_FILENAME = "score-manifest.json"
COMBINED_RELEASE_FILENAME = "release.json"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ENTRY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_]*$")
_ARCH_RE = re.compile(r"^[A-Za-z0-9_]+$")

#: 各清单允许的顶层键（严格模式拒绝未知键，防止字段拼写错误被静默忽略）。
_FACTOR_MANIFEST_KEYS = frozenset(
    {
        "schema",
        "version",
        "factor_release_id",
        "factor_schema_version",
        "abi_version",
        "architecture",
        "factors",
        "created_at",
    }
)
_FACTOR_FILE_KEYS = frozenset({"name", "file", "sha256", "abi_version"})
_SCORE_MANIFEST_KEYS = frozenset(
    {
        "schema",
        "version",
        "score_release_id",
        "pyz_file",
        "score_sha256",
        "entry",
        "model_path",
        "score_input_schema_version",
        "score_output_schema_version",
        "algorithm_version",
        "created_at",
    }
)
_COMBINED_RELEASE_KEYS = frozenset(
    {
        "release_id",
        "factor_release_id",
        "score_release_id",
        "factor_schema_version",
        "score_input_schema_version",
        "score_output_schema_version",
        "created_by",
        "created_at",
    }
)


class ManifestError(ValueError):
    """manifest 结构/一致性错误，携带逐条字段路径。"""

    def __init__(self, errors: Iterable[str]) -> None:
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


# ── 校验原语 ────────────────────────────────────────────────────────────────


def _check_keys(
    data: Mapping[str, Any], allowed: frozenset[str], path: str, errors: list[str]
) -> None:
    for key in data:
        if key not in allowed:
            errors.append(f"{path}.{key}: 未知字段")


def _check_uuid(value: Any, path: str, errors: list[str]) -> Optional[str]:
    if not isinstance(value, str):
        errors.append(f"{path}: 必须是字符串 UUID")
        return None
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        errors.append(f"{path}: 非法 UUID：{value!r}")
        return None
    # 规范化形式（小写、带连字符），便于跨表比较
    return str(parsed)


def _check_int(
    value: Any, path: str, errors: list[str], *, minimum: Optional[int] = None
) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        errors.append(f"{path}: 必须是整数")
        return None
    if minimum is not None and value < minimum:
        errors.append(f"{path}: 必须 >= {minimum}")
        return None
    return value


def _check_str(value: Any, path: str, errors: list[str]) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{path}: 必须是非空字符串")
        return None
    return value


def _check_sha256(value: Any, path: str, errors: list[str]) -> Optional[str]:
    if not isinstance(value, str):
        errors.append(f"{path}: 必须是十六进制字符串")
        return None
    if not _SHA256_RE.match(value):
        errors.append(f"{path}: 必须是 64 位小写十六进制 SHA-256")
        return None
    return value


def _check_relative_path(value: Any, path: str, errors: list[str]) -> Optional[str]:
    """只接受相对路径：拒绝绝对路径、`..`、反斜杠和空段。"""
    if not isinstance(value, str) or not value.strip():
        errors.append(f"{path}: 必须是非空相对路径")
        return None
    if value.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", value):
        errors.append(f"{path}: 不允许绝对路径：{value!r}")
        return None
    if "\\" in value:
        errors.append(f"{path}: 不允许反斜杠：{value!r}")
        return None
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        errors.append(f"{path}: 路径包含非法段：{value!r}")
        return None
    return value


def _check_iso_time(value: Any, path: str, errors: list[str]) -> Optional[str]:
    if not isinstance(value, str):
        errors.append(f"{path}: 必须是 ISO-8601 字符串")
        return None
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        errors.append(f"{path}: 非法 ISO-8601 时间：{value!r}")
        return None
    return value


# ── 数据模型 ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FactorFile:
    name: str
    file: str
    sha256: str
    abi_version: int = 1


@dataclass(frozen=True)
class FactorManifest:
    factor_release_id: str
    factor_schema_version: int
    abi_version: int
    architecture: str
    factors: tuple[FactorFile, ...]
    created_at: str
    version: int = FACTOR_MANIFEST_FORMAT_VERSION
    schema: str = FACTOR_MANIFEST_SCHEMA

    @property
    def factor_names(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.factors)

    def sha256_by_name(self) -> dict[str, str]:
        return {f.name: f.sha256 for f in self.factors}

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "version": self.version,
            "factor_release_id": self.factor_release_id,
            "factor_schema_version": self.factor_schema_version,
            "abi_version": self.abi_version,
            "architecture": self.architecture,
            "factors": [
                {
                    "name": f.name,
                    "file": f.file,
                    "sha256": f.sha256,
                    "abi_version": f.abi_version,
                }
                for f in self.factors
            ],
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class ScoreManifest:
    score_release_id: str
    pyz_file: str
    score_sha256: str
    entry: str
    model_path: str
    score_input_schema_version: int
    score_output_schema_version: int
    algorithm_version: str
    created_at: str
    version: int = SCORE_MANIFEST_FORMAT_VERSION
    schema: str = SCORE_MANIFEST_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "version": self.version,
            "score_release_id": self.score_release_id,
            "pyz_file": self.pyz_file,
            "score_sha256": self.score_sha256,
            "entry": self.entry,
            "model_path": self.model_path,
            "score_input_schema_version": self.score_input_schema_version,
            "score_output_schema_version": self.score_output_schema_version,
            "algorithm_version": self.algorithm_version,
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class CombinedRelease:
    release_id: str
    factor_release_id: str
    score_release_id: str
    factor_schema_version: int
    score_input_schema_version: int
    score_output_schema_version: int
    created_by: str
    created_at: str
    schema: str = COMBINED_RELEASE_SCHEMA

    def to_dict(self) -> dict[str, Any]:
        return {
            "release_id": self.release_id,
            "factor_release_id": self.factor_release_id,
            "score_release_id": self.score_release_id,
            "factor_schema_version": self.factor_schema_version,
            "score_input_schema_version": self.score_input_schema_version,
            "score_output_schema_version": self.score_output_schema_version,
            "created_by": self.created_by,
            "created_at": self.created_at,
        }


# ── 解析与校验 ──────────────────────────────────────────────────────────────


def parse_factor_manifest(
    data: Mapping[str, Any], *, require_complete: bool = True
) -> FactorManifest:
    """解析并校验 factor manifest。

    `require_complete=True`（默认）要求恰好是 :data:`FACTOR_NAMES` 的全集且顺序一致；
    `False` 只校验集合与唯一性，供“构建中”的中间态使用。
    """
    errors: list[str] = []
    if not isinstance(data, Mapping):
        raise ManifestError(["根节点必须是 JSON 对象"])
    _check_keys(data, _FACTOR_MANIFEST_KEYS, "$", errors)

    if data.get("schema") != FACTOR_MANIFEST_SCHEMA:
        errors.append(f"$.schema: 必须是 {FACTOR_MANIFEST_SCHEMA!r}")
    version = _check_int(data.get("version"), "$.version", errors, minimum=1)
    if version is not None and version != FACTOR_MANIFEST_FORMAT_VERSION:
        errors.append(
            f"$.version: 不支持的格式版本 {version}（期望 {FACTOR_MANIFEST_FORMAT_VERSION}）"
        )
    factor_release_id = _check_uuid(
        data.get("factor_release_id"), "$.factor_release_id", errors
    )
    schema_version = _check_int(
        data.get("factor_schema_version"), "$.factor_schema_version", errors, minimum=1
    )
    if schema_version is not None and schema_version != FACTOR_SCHEMA_VERSION:
        errors.append(
            f"$.factor_schema_version: 必须是 {FACTOR_SCHEMA_VERSION}（实际 {schema_version}）"
        )
    abi_version = _check_int(data.get("abi_version"), "$.abi_version", errors, minimum=1)
    architecture = _check_str(data.get("architecture"), "$.architecture", errors)
    if architecture is not None and not _ARCH_RE.match(architecture):
        errors.append(f"$.architecture: 非法架构名：{architecture!r}")
    created_at = _check_iso_time(data.get("created_at"), "$.created_at", errors)

    raw_factors = data.get("factors")
    factors: list[FactorFile] = []
    if not isinstance(raw_factors, list) or not raw_factors:
        errors.append("$.factors: 必须是非空数组")
    else:
        seen_names: set[str] = set()
        seen_files: set[str] = set()
        for index, item in enumerate(raw_factors):
            path = f"$.factors[{index}]"
            if not isinstance(item, Mapping):
                errors.append(f"{path}: 必须是 JSON 对象")
                continue
            _check_keys(item, _FACTOR_FILE_KEYS, path, errors)
            name = _check_str(item.get("name"), f"{path}.name", errors)
            file_name = _check_relative_path(item.get("file"), f"{path}.file", errors)
            sha = _check_sha256(item.get("sha256"), f"{path}.sha256", errors)
            item_abi = _check_int(
                item.get("abi_version"), f"{path}.abi_version", errors, minimum=1
            )
            if name is not None:
                if name in seen_names:
                    errors.append(f"{path}.name: 重复因子名：{name!r}")
                if name not in FACTOR_NAMES:
                    errors.append(f"{path}.name: 不是契约内因子：{name!r}")
                seen_names.add(name)
            if file_name is not None:
                if "/" in file_name:
                    errors.append(f"{path}.file: 因子文件必须是单层文件名：{file_name!r}")
                if file_name in seen_files:
                    errors.append(f"{path}.file: 重复文件：{file_name!r}")
                seen_files.add(file_name)
            if (
                item_abi is not None
                and abi_version is not None
                and item_abi != abi_version
            ):
                errors.append(
                    f"{path}.abi_version: 与 manifest 的 abi_version={abi_version} 不一致"
                )
            if name and file_name and sha and item_abi is not None:
                factors.append(
                    FactorFile(name=name, file=file_name, sha256=sha, abi_version=item_abi)
                )

        names = [f.name for f in factors]
        if require_complete:
            errors.extend(f"$.factors: {e}" for e in check_factor_order(names))

    if errors:
        raise ManifestError(errors)
    assert factor_release_id and abi_version and architecture and created_at
    return FactorManifest(
        factor_release_id=factor_release_id,
        factor_schema_version=schema_version or FACTOR_SCHEMA_VERSION,
        abi_version=abi_version,
        architecture=architecture,
        factors=tuple(factors),
        created_at=created_at,
        version=version or FACTOR_MANIFEST_FORMAT_VERSION,
    )


def parse_score_manifest(data: Mapping[str, Any]) -> ScoreManifest:
    errors: list[str] = []
    if not isinstance(data, Mapping):
        raise ManifestError(["根节点必须是 JSON 对象"])
    _check_keys(data, _SCORE_MANIFEST_KEYS, "$", errors)

    if data.get("schema") != SCORE_MANIFEST_SCHEMA:
        errors.append(f"$.schema: 必须是 {SCORE_MANIFEST_SCHEMA!r}")
    version = _check_int(data.get("version"), "$.version", errors, minimum=1)
    if version is not None and version != SCORE_MANIFEST_FORMAT_VERSION:
        errors.append(
            f"$.version: 不支持的格式版本 {version}（期望 {SCORE_MANIFEST_FORMAT_VERSION}）"
        )
    score_release_id = _check_uuid(
        data.get("score_release_id"), "$.score_release_id", errors
    )
    pyz_file = _check_relative_path(data.get("pyz_file"), "$.pyz_file", errors)
    if pyz_file is not None and "/" in pyz_file:
        errors.append(f"$.pyz_file: 必须是单层文件名：{pyz_file!r}")
    if pyz_file is not None and not pyz_file.endswith(".pyz"):
        errors.append(f"$.pyz_file: 必须以 .pyz 结尾：{pyz_file!r}")
    score_sha256 = _check_sha256(data.get("score_sha256"), "$.score_sha256", errors)
    entry = _check_str(data.get("entry"), "$.entry", errors)
    if entry is not None and not _ENTRY_RE.match(entry):
        errors.append(f"$.entry: 必须是 'module:attribute' 形式：{entry!r}")
    model_path = _check_relative_path(data.get("model_path"), "$.model_path", errors)
    input_schema = _check_int(
        data.get("score_input_schema_version"),
        "$.score_input_schema_version",
        errors,
        minimum=1,
    )
    if input_schema is not None and input_schema != SCORE_INPUT_SCHEMA_VERSION:
        errors.append(
            f"$.score_input_schema_version: 必须是 {SCORE_INPUT_SCHEMA_VERSION}（实际 {input_schema}）"
        )
    output_schema = _check_int(
        data.get("score_output_schema_version"),
        "$.score_output_schema_version",
        errors,
        minimum=1,
    )
    if output_schema is not None and output_schema != SCORE_OUTPUT_SCHEMA_VERSION:
        errors.append(
            f"$.score_output_schema_version: 必须是 {SCORE_OUTPUT_SCHEMA_VERSION}（实际 {output_schema}）"
        )
    algorithm_version = _check_str(
        data.get("algorithm_version"), "$.algorithm_version", errors
    )
    created_at = _check_iso_time(data.get("created_at"), "$.created_at", errors)

    if errors:
        raise ManifestError(errors)
    assert score_release_id and pyz_file and score_sha256 and entry
    assert model_path and algorithm_version and created_at
    return ScoreManifest(
        score_release_id=score_release_id,
        pyz_file=pyz_file,
        score_sha256=score_sha256,
        entry=entry,
        model_path=model_path,
        score_input_schema_version=input_schema or SCORE_INPUT_SCHEMA_VERSION,
        score_output_schema_version=output_schema or SCORE_OUTPUT_SCHEMA_VERSION,
        algorithm_version=algorithm_version,
        created_at=created_at,
        version=version or SCORE_MANIFEST_FORMAT_VERSION,
    )


def parse_combined_release(data: Mapping[str, Any]) -> CombinedRelease:
    errors: list[str] = []
    if not isinstance(data, Mapping):
        raise ManifestError(["根节点必须是 JSON 对象"])
    _check_keys(data, _COMBINED_RELEASE_KEYS, "$", errors)

    release_id = _check_uuid(data.get("release_id"), "$.release_id", errors)
    factor_release_id = _check_uuid(
        data.get("factor_release_id"), "$.factor_release_id", errors
    )
    score_release_id = _check_uuid(
        data.get("score_release_id"), "$.score_release_id", errors
    )
    factor_schema_version = _check_int(
        data.get("factor_schema_version"), "$.factor_schema_version", errors, minimum=1
    )
    input_schema = _check_int(
        data.get("score_input_schema_version"),
        "$.score_input_schema_version",
        errors,
        minimum=1,
    )
    output_schema = _check_int(
        data.get("score_output_schema_version"),
        "$.score_output_schema_version",
        errors,
        minimum=1,
    )
    created_by = _check_str(data.get("created_by"), "$.created_by", errors)
    created_at = _check_iso_time(data.get("created_at"), "$.created_at", errors)

    if errors:
        raise ManifestError(errors)
    assert release_id and factor_release_id and score_release_id
    assert factor_schema_version and input_schema and output_schema
    assert created_by and created_at
    return CombinedRelease(
        release_id=release_id,
        factor_release_id=factor_release_id,
        score_release_id=score_release_id,
        factor_schema_version=factor_schema_version,
        score_input_schema_version=input_schema,
        score_output_schema_version=output_schema,
        created_by=created_by,
        created_at=created_at,
    )


def check_release_binding(
    release: CombinedRelease,
    factor: FactorManifest,
    score: ScoreManifest,
) -> list[str]:
    """combined release 与两份 manifest 的绑定一致性（设计 §3.3）。"""
    errors: list[str] = []
    if release.factor_release_id != factor.factor_release_id:
        errors.append(
            "$.factor_release_id: 与因子 manifest 不一致"
            f"（{release.factor_release_id} != {factor.factor_release_id}）"
        )
    if release.score_release_id != score.score_release_id:
        errors.append(
            "$.score_release_id: 与 score manifest 不一致"
            f"（{release.score_release_id} != {score.score_release_id}）"
        )
    if release.factor_schema_version != factor.factor_schema_version:
        errors.append(
            "$.factor_schema_version: 与因子 manifest 不一致"
            f"（{release.factor_schema_version} != {factor.factor_schema_version}）"
        )
    if release.score_input_schema_version != score.score_input_schema_version:
        errors.append(
            "$.score_input_schema_version: 与 score manifest 不一致"
            f"（{release.score_input_schema_version} != {score.score_input_schema_version}）"
        )
    if release.score_output_schema_version != score.score_output_schema_version:
        errors.append(
            "$.score_output_schema_version: 与 score manifest 不一致"
            f"（{release.score_output_schema_version} != {score.score_output_schema_version}）"
        )
    return errors


# ── 文件读写 ────────────────────────────────────────────────────────────────


def _load_json(path: str | Path) -> Mapping[str, Any]:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, Mapping):
        raise ManifestError([f"{path}: 根节点必须是 JSON 对象"])
    return raw


def load_factor_manifest(
    path: str | Path, *, require_complete: bool = True
) -> FactorManifest:
    return parse_factor_manifest(_load_json(path), require_complete=require_complete)


def load_score_manifest(path: str | Path) -> ScoreManifest:
    return parse_score_manifest(_load_json(path))


def load_combined_release(path: str | Path) -> CombinedRelease:
    return parse_combined_release(_load_json(path))


def dump_json(data: Mapping[str, Any], path: str | Path) -> None:
    """写 JSON（UTF-8、缩进 2、末尾换行），用于构建 release 元数据。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=False) + "\n",
        encoding="utf-8",
    )


def load_release_bundle(
    factor_manifest_path: str | Path,
    score_manifest_path: str | Path,
    release_path: str | Path,
) -> tuple[CombinedRelease, FactorManifest, ScoreManifest]:
    """一次读齐 three 份文件并校验绑定关系（启动/切换前复核用）。"""
    release = load_combined_release(release_path)
    factor = load_factor_manifest(factor_manifest_path)
    score = load_score_manifest(score_manifest_path)
    errors = check_release_binding(release, factor, score)
    if errors:
        raise ManifestError(errors)
    return release, factor, score
