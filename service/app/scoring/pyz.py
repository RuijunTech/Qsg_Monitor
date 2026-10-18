"""`.pyz` 解压与入口校验（P2-05）。

两段式（设计 §4.2）：

1. 上传阶段只做 zip 结构检查（见 :mod:`app.scoring.uploads`）；
2. `validate_score` 步骤把 `.pyz` 解压到 `expanded/sha256-<hash>/`，再由
   supervisor 起一次性子进程（:mod:`app.scoring._pyz_probe`）做
   `load_model` / `predict` / 契约校验。FastAPI 进程永不 import 该包。

解压对 zip 条目做路径穿越检查，先写临时目录再原子重命名，避免半截 expanded。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from . import layout
from .contracts import DEFAULT_MODEL_PATH, DEFAULT_SCORE_ENTRY, FACTOR_NAMES

PROBE_SCRIPT = Path(__file__).with_name("_pyz_probe.py")
EXTRACT_MARKER = ".extracted"
DEFAULT_TIMEOUT_S = 120.0


class PyzError(RuntimeError):
    """解压/校验的系统级错误。"""


class PyzInvalid(PyzError):
    """`.pyz` 内容不合法（zip 结构/路径穿越）。"""


@dataclass(frozen=True)
class ScoreValidation:
    ok: bool
    entry: str
    expanded: str
    output_rows: int = 0
    output_columns: tuple[str, ...] = ()
    contract: Optional[dict] = None
    errors: tuple[str, ...] = field(default_factory=tuple)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "ScoreValidation":
        return cls(
            ok=bool(payload.get("ok")),
            entry=str(payload.get("entry", "")),
            expanded=str(payload.get("expanded", "")),
            output_rows=int(payload.get("output_rows") or 0),
            output_columns=tuple(payload.get("output_columns") or ()),
            contract=payload.get("contract"),
            errors=tuple(payload.get("errors") or ()),
            raw=payload,
        )


def _safe_members(zf: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    members: list[zipfile.ZipInfo] = []
    for info in zf.infolist():
        name = info.filename
        if name.startswith(("/", "\\")) or ".." in name.split("/"):
            raise PyzInvalid(f"zip 包含非法路径：{name!r}")
        members.append(info)
    return members


def extract_pyz(
    pyz_path: str | Path,
    sha256: str,
    *,
    dest_root: Optional[str | Path] = None,
) -> Path:
    """解压到 `expanded/sha256-<hash>/`；已解压则直接复用（幂等）。"""
    source = Path(pyz_path)
    if not source.is_file():
        raise PyzInvalid(f".pyz 不存在：{source}")

    target = (
        Path(dest_root) / f"sha256-{sha256}"
        if dest_root is not None
        else layout.expanded_dir(sha256)
    )
    marker = target / EXTRACT_MARKER
    if marker.is_file() and (target / "__main__.py").is_file():
        return target

    staging = target.with_name(target.name + f".tmp-{os.getpid()}")
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=False)

    try:
        with zipfile.ZipFile(source) as zf:
            members = _safe_members(zf)
            if not any(m.filename == "__main__.py" for m in members):
                raise PyzInvalid("`.pyz` 缺少 __main__.py")
            zf.extractall(staging)
        (staging / EXTRACT_MARKER).write_text(sha256 + "\n", encoding="utf-8")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        os.replace(staging, target)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return target


def parse_probe_output(stdout: str) -> dict[str, Any]:
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict) and "ok" in payload:
            return payload
    raise PyzError(f"校验探针没有输出 JSON：{stdout[-300:]!r}")


def validate_pyz(
    expanded_dir: str | Path,
    *,
    entry: str = DEFAULT_SCORE_ENTRY,
    model_path: str = DEFAULT_MODEL_PATH,
    columns: tuple[str, ...] = FACTOR_NAMES,
    rows: int = 2,
    timeout: float = DEFAULT_TIMEOUT_S,
    python_executable: Optional[str] = None,
) -> ScoreValidation:
    """一次性子进程校验入口/模型/predict/契约；返回结构化结果。"""
    expanded = Path(expanded_dir)
    if not (expanded / "__main__.py").is_file():
        return ScoreValidation(
            ok=False,
            entry=entry,
            expanded=str(expanded),
            errors=(f"expanded 目录不完整：{expanded}",),
        )

    cmd = [
        python_executable or sys.executable,
        "-I",
        str(PROBE_SCRIPT),
        "--expanded",
        str(expanded),
        "--entry",
        entry,
        "--model-path",
        model_path,
        "--columns",
        json.dumps(list(columns)),
        "--rows",
        str(rows),
    ]
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(expanded),
        )
    except subprocess.TimeoutExpired:
        return ScoreValidation(
            ok=False,
            entry=entry,
            expanded=str(expanded),
            errors=(f"校验超时（{timeout}s）",),
        )
    except OSError as exc:
        raise PyzError(f"无法启动校验子进程：{exc}") from exc

    try:
        payload = parse_probe_output(completed.stdout)
    except PyzError:
        return ScoreValidation(
            ok=False,
            entry=entry,
            expanded=str(expanded),
            errors=(
                f"校验子进程异常（exit={completed.returncode}）："
                f"{completed.stderr.strip()[-300:]}",
            ),
        )
    return ScoreValidation.from_payload(payload)


def require_valid_pyz(
    expanded_dir: str | Path,
    *,
    entry: str = DEFAULT_SCORE_ENTRY,
    model_path: str = DEFAULT_MODEL_PATH,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> ScoreValidation:
    result = validate_pyz(expanded_dir, entry=entry, model_path=model_path, timeout=timeout)
    if not result.ok:
        raise PyzError("; ".join(result.errors) or "`.pyz` 校验失败")
    return result
