"""部署初始化命令（P1-08，设计 §12.1）。

    python -m app.scoring.init_release \
        --factors-dir /path/to/factors --pyz /path/to/limit_up.pyz \
        --created-by ops

流程严格按 §12.1：校验 8 个因子 → 一次性子进程校验 `.pyz` → 生成两份 manifest →
合并为 combined release → 登记 8 条文件名映射 → 写 `runtime_state` 正式版本与段名。
**不允许启动时扫描目录猜测正式版本**：这里显式注册，之后 `runtime_state` 是唯一权威。
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

from . import aliases, control_db, layout, pyz, release_builder, releases, runtime_state, validator
from .contracts import FACTOR_NAMES, FACTOR_SCHEMA_VERSION, SCORE_INPUT_SCHEMA_VERSION

FACTOR_SEGMENT_INITIAL = "qsg_factors_main_initial"
SCORE_SEGMENT_INITIAL = "qsg_score_main_initial_1"


class InitReleaseError(RuntimeError):
    """初始化失败（构件非法/已初始化/文件缺失）。"""


@dataclass
class InitResult:
    release_id: str
    factor_release_id: str
    score_release_id: str
    factor_shared_memory: str
    score_segment_id: str
    expanded_dir: str
    aliases: list[dict] = field(default_factory=list)
    dry_run: bool = False

    def as_dict(self) -> dict:
        return {
            "release_id": self.release_id,
            "factor_release_id": self.factor_release_id,
            "score_release_id": self.score_release_id,
            "factor_shared_memory": self.factor_shared_memory,
            "score_segment_id": self.score_segment_id,
            "expanded_dir": self.expanded_dir,
            "aliases": self.aliases,
            "dry_run": self.dry_run,
        }


def _resolve_factor_files(
    conn, factors_dir: Path
) -> dict[str, Path]:
    if not factors_dir.is_dir():
        raise InitReleaseError(f"因子目录不存在：{factors_dir}")
    aliases.ensure_initial_aliases(conn)
    found: dict[str, Path] = {}
    unknown: list[str] = []
    for path in sorted(factors_dir.glob("*.so")):
        try:
            alias = aliases.resolve_alias(conn, path.name)
        except aliases.UnknownUploadFile:
            # 允许 `<factor_name>.so` 的开发写法，但仍登记成别名
            if path.stem in FACTOR_NAMES:
                alias = aliases.register_alias(
                    conn, filename=path.name, factor_name=path.stem
                )
            else:
                unknown.append(path.name)
                continue
        if alias.factor_name in found:
            raise InitReleaseError(
                f"因子 {alias.factor_name} 对应多个文件：{found[alias.factor_name].name} / {path.name}"
            )
        found[alias.factor_name] = path
    if unknown:
        raise InitReleaseError(f"未登记的因子文件名：{', '.join(unknown)}")
    missing = [name for name in FACTOR_NAMES if name not in found]
    if missing:
        raise InitReleaseError(f"缺少因子文件：{', '.join(missing)}")
    return found


def _validate_factors(files: dict[str, Path], *, skip: bool) -> dict[str, str]:
    if skip:
        return {name: release_builder.sha256_file(path) for name, path in files.items()}
    shas: dict[str, str] = {}
    for name in FACTOR_NAMES:
        result = validator.validate_factor_file(files[name])
        if not result.ok:
            raise InitReleaseError(f"因子 {name} 校验失败：{'; '.join(result.errors) or result}")
        if not result.abi_symbol_present:
            raise InitReleaseError(f"因子 {name} 未导出 ABI 版本符号")
        shas[name] = result.sha256 or release_builder.sha256_file(files[name])
    return shas


def init_initial_release(
    conn,
    *,
    factors_dir: str | Path,
    pyz_path: str | Path,
    created_by: str,
    dry_run: bool = False,
    force: bool = False,
    skip_so_validation: bool = False,
    factor_segment: str = FACTOR_SEGMENT_INITIAL,
    score_segment: str = SCORE_SEGMENT_INITIAL,
) -> InitResult:
    if not created_by.strip():
        raise InitReleaseError("created_by 不能为空")
    state = runtime_state.get_runtime_state(conn)
    if state.actual_release_id and not force:
        raise InitReleaseError(
            f"已存在正式版本 {state.actual_release_id}；如需重建请显式 --force"
        )

    files = _resolve_factor_files(conn, Path(factors_dir))
    _validate_factors(files, skip=skip_so_validation)

    pyz_source = Path(pyz_path)
    if not pyz_source.is_file():
        raise InitReleaseError(f"打分构件不存在：{pyz_source}")
    digest = release_builder.sha256_file(pyz_source)
    expanded = pyz.extract_pyz(pyz_source, digest)
    validation = pyz.validate_pyz(expanded)
    if not validation.ok:
        raise InitReleaseError(f"`.pyz` 校验失败：{'; '.join(validation.errors)}")
    contract = validation.contract or {}
    for key, expected in (
        ("input_schema_version", SCORE_INPUT_SCHEMA_VERSION),
        ("output_schema_version", 1),
    ):
        actual = contract.get(key)
        if actual is not None and actual != expected:
            raise InitReleaseError(f"`.pyz` contract.{key}={actual}，要求 {expected}")

    alias_plan = [
        {
            "filename": files[name].name,
            "factor_name": name,
            "architecture": aliases.DEFAULT_ARCHITECTURE,
            "abi_version": 1,
        }
        for name in FACTOR_NAMES
    ]

    if dry_run:
        return InitResult(
            release_id="",
            factor_release_id="",
            score_release_id="",
            factor_shared_memory=factor_segment,
            score_segment_id=score_segment,
            expanded_dir=str(expanded),
            aliases=alias_plan,
            dry_run=True,
        )

    factor_built = release_builder.build_factor_release(files)
    score_built = release_builder.build_score_release(pyz_source)
    combined = release_builder.combine_releases(
        conn,
        factor_built.manifest,
        score_built.manifest,
        created_by=created_by,
    )

    for name in FACTOR_NAMES:
        aliases.register_alias(
            conn,
            filename=files[name].name,
            factor_name=name,
            abi_version=1,
        )

    runtime_state.activate_without_candidate(
        conn,
        release_id=combined.release_id,
        factor_segment=factor_segment,
        score_segment=score_segment,
    )
    return InitResult(
        release_id=combined.release_id,
        factor_release_id=combined.factor_release_id,
        score_release_id=combined.score_release_id,
        factor_shared_memory=factor_segment,
        score_segment_id=score_segment,
        expanded_dir=str(expanded),
        aliases=alias_plan,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.scoring.init_release")
    parser.add_argument("--factors-dir", required=True, help="含 8 个 .so 的目录")
    parser.add_argument("--pyz", required=True, help="打分构件 limit_up.pyz")
    parser.add_argument("--created-by", required=True)
    parser.add_argument("--control-db", default=None, help="覆盖控制库路径")
    parser.add_argument("--dry-run", action="store_true", help="只校验，不写库/不建 release")
    parser.add_argument("--force", action="store_true", help="已有正式版本时强制重建")
    parser.add_argument(
        "--skip-so-validation",
        action="store_true",
        help="跳过 Rust ABI 校验（仅限离线排障）",
    )
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.control_db:
        import os

        os.environ["QSG_SCORING_CONTROL_DB"] = args.control_db
    db_path = control_db.init_control_db()
    conn = control_db.connect(db_path)
    try:
        result = init_initial_release(
            conn,
            factors_dir=args.factors_dir,
            pyz_path=args.pyz,
            created_by=args.created_by,
            dry_run=args.dry_run,
            force=args.force,
            skip_so_validation=args.skip_so_validation,
        )
    except (
        InitReleaseError,
        validator.ValidatorUnavailable,
        validator.FactorValidationFailed,
        pyz.PyzError,
        release_builder.ReleaseBuildError,
        aliases.AliasError,
        runtime_state.RuntimeStateError,
    ) as exc:
        print(f"初始化失败：{exc}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(json.dumps(result.as_dict(), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
