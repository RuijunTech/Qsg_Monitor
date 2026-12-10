#!/usr/bin/env python3
"""注册 12 特征炸板模型（`pkl/seal_open.pkl` → 看板「炸板率」列）。

用法（service 目录下）::

    .venv/bin/python scripts/register_seal_open_model.py            # 默认 seal_open/v1
    .venv/bin/python scripts/register_seal_open_model.py --disable-model   # 临时停跑

做的事（全部**先校验再写库**，任一步失败不落库）：

1. 校验 bundle：``<expanded>/model/{seal_open.pkl, feature_map.csv}``；
2. 加载校验：`app.models.seal_open:load_model` —— booster `num_feature` 必须 12、
   特征名逐位一致、bundle 映射表与代码规格逐行一致；
3. UPSERT ``model_registry``：`entry=app.models.seal_open:load_model`；
4. UPSERT ``board_model_column``：登记 `seal_open_prob` 一列（label=炸板率、format=prob）。

幂等：重复执行只更新同一行。盘中改 `model_version` 会被 Runner 的 D16 守护拒绝，
需重启 Runner；新增/启停模型下一轮（registry 60s 刷新）即生效。

**因子段**：本模型只吃 `limitup_seal_break_feats`（`score_so/1204/seal_open.so`）。
2026-12-05 起因子链已合并为单链，它与 `limit_up_v3` 读同一个因子段；仍建议在
`.env` 的 ``QSG_MODEL_FACTOR_SEGMENT`` 显式写 ``seal_open=<段名>``，防止段名
调整后漏映射（未列出的模型会落到默认 `QSG_FACTOR_SEGMENT`）。
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SERVICE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_DIR))

from app.models.seal_open import OUT_SEAL_OPEN, SealOpenError, load_model  # noqa: E402
from app.persistence.schema import init_immutable_db  # noqa: E402
from app.score.seal_open import MAP_FILENAME, N_FEATURES  # noqa: E402

ENTRY = "app.models.seal_open:load_model"
CST = ZoneInfo("Asia/Shanghai")
MAX_NAME_BYTES = 24  # 分数段帧字段上限


def _fail(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"错误：{msg}", file=sys.stderr)
    raise SystemExit(1)


def _check_name(value: str, what: str) -> str:
    if not value or "." in value or len(value.encode("utf-8")) >= MAX_NAME_BYTES:
        _fail(f"非法 {what}：{value!r}（非空、不含 '.'、< {MAX_NAME_BYTES}B）")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="注册 12 特征炸板模型")
    parser.add_argument("--db", default="", help="不可变状态库路径（默认 $IMMUTABLE_DB）")
    parser.add_argument("--models-root", default="", help="模型根目录（默认 $QSG_MODELS_ROOT 或 service/models）")
    parser.add_argument("--model-id", default="seal_open", help="registry 模型 ID（默认 seal_open）")
    parser.add_argument("--model-version", default="v1")
    parser.add_argument("--bundle", default="", help="相对 models_root 的版本目录（默认 <model_id>/<version>）")
    parser.add_argument("--display-name", default="炸板模型")
    parser.add_argument("--label", default="炸板率", help="看板列 label")
    parser.add_argument("--display-order", type=int, default=99)
    parser.add_argument("--disable-model", action="store_true", help="登记为 enabled=0（停跑）")
    parser.add_argument("--skip-load-check", action="store_true", help="跳过加载校验（仅排障用）")
    args = parser.parse_args(argv)

    db_path = args.db or os.getenv("IMMUTABLE_DB", "")
    if not db_path:
        _fail("缺少 --db 或 $IMMUTABLE_DB")
    models_root = Path(
        args.models_root
        or os.getenv("QSG_MODELS_ROOT", "").strip()
        or (SERVICE_DIR / "models")
    )
    model_id = _check_name(args.model_id, "model_id")
    _check_name(OUT_SEAL_OPEN, "output_name")
    bundle_rel = args.bundle or f"{model_id}/{args.model_version}"
    bundle = models_root / bundle_rel

    # ── 1. bundle ──────────────────────────────────────────────────────────
    model_dir = bundle / "model"
    if not model_dir.is_dir():
        _fail(f"bundle 目录不存在：{model_dir}")
    weights = model_dir / "seal_open.pkl"
    if not weights.is_file():
        _fail(f"缺少权重：{weights}")
    if not (model_dir / MAP_FILENAME).is_file():
        print(
            f"警告：{model_dir / MAP_FILENAME} 不存在 —— 加载期会跳过映射表一致性校验",
            file=sys.stderr,
        )

    # ── 2. 加载校验 ────────────────────────────────────────────────────────
    if args.skip_load_check:
        print("跳过加载校验（--skip-load-check）")
    else:
        try:
            model = load_model(model_dir)
        except SealOpenError as exc:
            _fail(str(exc))
        contract = model.contract()
        assert contract["input"]["n_features"] == N_FEATURES
        assert contract["output"]["fields"] == [OUT_SEAL_OPEN]
        print(
            f"加载校验通过：{contract['input']['n_features']} 特征，"
            f"输出 {contract['output']['fields']}，"
            f"映射表校验={'是' if contract['map_verified'] else '否（缺文件）'}"
        )

    # ── 3/4. 落库 ──────────────────────────────────────────────────────────
    if not Path(db_path).is_file():
        _fail(f"不可变状态库不存在：{db_path}")
    init_immutable_db(db_path)
    now = datetime.now(CST).isoformat(timespec="seconds")
    enabled = 0 if args.disable_model else 1

    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute(
            "INSERT INTO model_registry (model_id, model_version, enabled, display_name, "
            " admission_output, expanded_path, entry, input_factors, timeout_s, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(model_id) DO UPDATE SET model_version=excluded.model_version, "
            " enabled=excluded.enabled, display_name=excluded.display_name, "
            " expanded_path=excluded.expanded_path, entry=excluded.entry, "
            " updated_at=excluded.updated_at",
            (
                model_id, args.model_version, enabled, args.display_name, None,
                bundle_rel, ENTRY, None, None, now,
            ),
        )
        conn.execute(
            "INSERT INTO board_model_column (column_key, model_id, output_name, label, "
            " display_order, format, unit, sortable, enabled) "
            "VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(column_key) DO UPDATE SET model_id=excluded.model_id, "
            " output_name=excluded.output_name, label=excluded.label, "
            " display_order=excluded.display_order, format=excluded.format, "
            " unit=excluded.unit, sortable=excluded.sortable, enabled=excluded.enabled",
            (
                f"{model_id}.{OUT_SEAL_OPEN}", model_id, OUT_SEAL_OPEN, args.label,
                args.display_order, "prob", None, 1, enabled,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    print(
        f"已注册：model_id={model_id} version={args.model_version} "
        f"expanded_path={bundle_rel} 列={model_id}.{OUT_SEAL_OPEN}（{args.label}）"
    )
    print("提示：该模型与 limit_up_v3 读同一因子段，建议在 QSG_MODEL_FACTOR_SEGMENT 显式映射；"
          "盘中改 model_version 会被 Runner 拒绝（D16），需重启 Runner。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
