"""因子 `.so` 校验（P2-04 Python 侧）。

所有重活交给 Rust bin `qsg-factor-validate`（`qsg-aggregation/crates/factor-validate`）：
ELF 头/架构/导出符号/ABI 常量/SHA-256。**FastAPI 进程不 dlopen 不可信 `.so`**，
校验通过一次性子进程完成（决策 D7）。

bin 位置解析顺序：
1. 环境变量 `QSG_FACTOR_VALIDATOR_BIN`（部署时显式指定）；
2. 仓库内 `qsg-aggregation/target/{debug,release}/qsg-factor-validate`（开发/CI）；
3. `PATH` 中的 `qsg-factor-validate`。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

BINARY_NAME = "qsg-factor-validate"
ENV_BIN = "QSG_FACTOR_VALIDATOR_BIN"
DEFAULT_TIMEOUT_S = 30
_EXIT_OK = 0


class ValidatorUnavailable(RuntimeError):
    """校验 bin 不存在/不可执行（运维问题，不是构件问题）。"""


class ValidatorError(RuntimeError):
    """校验 bin 输出不可解析/超时等系统级错误。"""


class FactorValidationFailed(RuntimeError):
    def __init__(self, result: "FactorValidation") -> None:
        self.result = result
        super().__init__("; ".join(result.errors) or "因子校验失败")


@dataclass(frozen=True)
class FactorValidation:
    ok: bool
    path: str
    sha256: Optional[str] = None
    architecture: Optional[str] = None
    missing_symbols: tuple[str, ...] = ()
    abi_symbol_present: bool = False
    runtime_abi_version: Optional[int] = None
    errors: tuple[str, ...] = field(default_factory=tuple)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_payload(cls, path: str, payload: dict[str, Any]) -> "FactorValidation":
        return cls(
            ok=bool(payload.get("ok")),
            path=str(payload.get("file", path)),
            sha256=payload.get("sha256"),
            architecture=payload.get("architecture"),
            missing_symbols=tuple(payload.get("missing_symbols") or ()),
            abi_symbol_present=bool(payload.get("abi_symbol_present")),
            runtime_abi_version=payload.get("runtime_abi_version"),
            errors=tuple(payload.get("errors") or ()),
            raw=payload,
        )


def _candidates() -> list[Path]:
    repo_root = Path(__file__).resolve().parents[3]
    agg = repo_root.parent / "qsg-aggregation"
    found = [
        agg / "target" / "debug" / BINARY_NAME,
        agg / "target" / "release" / BINARY_NAME,
    ]
    on_path = shutil.which(BINARY_NAME)
    if on_path:
        found.append(Path(on_path))
    return found


def find_validator_binary(explicit: Optional[str | Path] = None) -> Path:
    if explicit is not None:
        path = Path(explicit)
        if not path.is_file():
            raise ValidatorUnavailable(f"校验 bin 不存在：{path}")
        return path

    env_bin = os.getenv(ENV_BIN, "").strip()
    if env_bin:
        path = Path(env_bin)
        if not path.is_file():
            raise ValidatorUnavailable(f"{ENV_BIN} 指向不存在的文件：{path}")
        return path

    for candidate in _candidates():
        if candidate.is_file():
            return candidate
    raise ValidatorUnavailable(
        f"找不到 {BINARY_NAME}；请先构建 "
        "`cargo build -p factor-validate --release` 或设置 " + ENV_BIN
    )


def validate_factor_file(
    path: str | Path,
    *,
    expected_sha256: Optional[str] = None,
    expected_abi: int = 1,
    call_abi: bool = False,
    binary: Optional[str | Path] = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> FactorValidation:
    """跑一次校验；校验不通过返回 `ok=False`（不抛异常），系统故障才抛。"""
    file_path = Path(path)
    if not file_path.is_file():
        return FactorValidation(
            ok=False, path=str(file_path), errors=(f"文件不存在：{file_path}",)
        )

    exe = find_validator_binary(binary)
    cmd = [
        str(exe),
        "--file",
        str(file_path),
        "--abi-version",
        str(expected_abi),
        "--compact",
    ]
    if expected_sha256:
        cmd += ["--sha256", expected_sha256]
    if call_abi:
        cmd.append("--call-abi")

    try:
        completed = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired as exc:
        raise ValidatorError(f"校验超时（{timeout}s）：{file_path}") from exc
    except OSError as exc:
        raise ValidatorUnavailable(f"无法执行校验 bin：{exc}") from exc

    stdout = completed.stdout.strip()
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ValidatorError(
            f"校验 bin 输出不可解析（exit={completed.returncode}）：{stdout[:200]!r} "
            f"stderr={completed.stderr[:200]!r}"
        ) from exc

    result = FactorValidation.from_payload(str(file_path), payload)
    if completed.returncode not in (_EXIT_OK, 1):
        raise ValidatorError(
            f"校验 bin 异常退出（exit={completed.returncode}）：{payload.get('errors')}"
        )
    return result


def require_valid_factor(
    path: str | Path,
    *,
    expected_sha256: Optional[str] = None,
    expected_abi: int = 1,
    call_abi: bool = False,
    binary: Optional[str | Path] = None,
) -> FactorValidation:
    """校验失败抛 :class:`FactorValidationFailed`（给 `validate_factor` 步骤用）。"""
    result = validate_factor_file(
        path,
        expected_sha256=expected_sha256,
        expected_abi=expected_abi,
        call_abi=call_abi,
        binary=binary,
    )
    if not result.ok:
        raise FactorValidationFailed(result)
    return result
