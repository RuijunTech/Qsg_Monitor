#!/usr/bin/env python3
"""注册 249 特征模型（`limit_up_b0_clf.pkl`，只出 `seal_prob`）。

用法（service 目录下）::

    .venv/bin/python scripts/register_pkl249_model.py            # 默认 limit_up_v3/v1
    .venv/bin/python scripts/register_pkl249_model.py --admission-output limit_up_v3.seal_prob
    .venv/bin/python scripts/register_pkl249_model.py --disable-admission   # 不设准入门槛来源

做的事（全部**先校验再写库**，任一步失败不落库）：

1. 校验 bundle：``<expanded>/model/{limit_up_b0_clf.pkl, feature_map.csv}``；
2. 加载校验：`app.models.pkl249:load_model` —— booster `num_feature` 必须 249、
   特征名逐位一致、bundle 映射表与代码规格逐行一致；
3. UPSERT ``model_registry``：`entry=app.models.pkl249:load_model`；
4. UPSERT ``board_model_column``：**只登记 `seal_prob` 一列**（`score` 不产出，
   不登记 —— 登记了也永远是 `-`，会误导排序）；
5. `--admission-output` 非空时，把**其它**模型的 `admission_output` 清空
   （D19 只允许一个准入主模型，否则 `load_admission_output` 取到哪行不确定）。

幂等：重复执行只更新同一行。盘中改 `model_version` 会被 Runner 的 D16 守护拒绝，
需重启 Runner；新增/启停模型下一轮（registry 60s 刷新）即生效。
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SERVICE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_DIR))

from app.models.pkl249 import Pkl249Error, load_model  # noqa: E402
from app.persistence.schema import init_immutable_db  # noqa: E402
from app.score.pkl249 import MAP_FILENAME, N_FEATURES  # noqa: E402

ENTRY = "app.models.pkl249:load_model"
OUTPUT_NAME = "seal_prob"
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
    parser = argparse.ArgumentParser(description="注册 249 特征 pkl 模型")
    parser.add_argument("--db", default="", help="不可变状态库路径（默认 $IMMUTABLE_DB）")
    parser.add_argument("--models-root", default="", help="模型根目录（默认 $QSG_MODELS_ROOT 或 service/models）")
    parser.add_argument("--model-id", default="limit_up_v3", help="registry 模型 ID（默认 limit_up_v3）")
    parser.add_argument("--model-version", default="v1")
    parser.add_argument("--bundle", default="", help="相对 models_root 的版本目录（默认 <model_id>/<version>）")
    parser.add_argument("--display-name", default="涨停249特征")
    parser.add_argument("--label", default="封板概率", help="看板列 label")
    parser.add_argument("--display-order", type=int, default=100)
    parser.add_argument(
        "--admission-output", default="",
        help="设为看板准入门槛来源（如 limit_up_v3.seal_prob）；默认清空（沿用现值）",
    )
    parser.add_argument("--disable-admission", action="store_true", help="把本模型注册为准入门槛来源并清空其它")
    parser.add_argument("--skip-load-check", action="store_true", help="跳过加载校验（仅排障用）")
    args = parser.parse_args(argv)

    import os

    db_path = args.db or os.getenv("IMMUTABLE_DB", "")
    if not db_path:
        _fail("缺少 --db 或 $IMMUTABLE_DB")
    models_root = Path(
        args.models_root
        or os.getenv("QSG_MODELS_ROOT", "").strip()
        or (SERVICE_DIR / "models")
    )
    model_id = _check_name(args.model_id, "model_id")
    _check_name(OUTPUT_NAME, "output_name")
    bundle = models_root / (args.bundle or f"{model_id}/{args.model_version}")

    # ── 1. bundle ──────────────────────────────────────────────────────────
    model_dir = bundle / "model"
    if not model_dir.is_dir():
        _fail(f"bundle 目录不存在：{model_dir}")
    weights = model_dir / "limit_up_b0_clf.pkl"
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
        except Pkl249Error as exc:
            _fail(str(exc))
        contract = model.contract()
        assert contract["input"]["n_features"] == N_FEATURES
        assert contract["output"]["fields"] == [OUTPUT_NAME]
        print(
            f"加载校验通过：{contract['input']['n_features']} 特征，"
            f"输出 {contract['output']['fields']}，"
            f"映射表校验={'是' if contract['map_verified'] else '否（缺文件）'}"
        )

    # ── 3/4/5. 落库 ────────────────────────────────────────────────────────
    if not Path(db_path).is_file():
        _fail(f"不可变状态库不存在：{db_path}")
    init_immutable_db(db_path)
    now = datetime.now(CST).isoformat(timespec="seconds")
    admission = ""
    if args.disable_admission:
        admission = f"{model_id}.{OUTPUT_NAME}"
    elif args.admission_output:
        admission = args.admission_output
        if "." not in admission:
            _fail(f"--admission-output 必须形如 <model_id>.<output_name>：{admission!r}")

    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute(
            "INSERT INTO model_registry (model_id, model_version, enabled, display_name, "
            " admission_output, expanded_path, entry, input_factors, timeout_s, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(model_id) DO UPDATE SET model_version=excluded.model_version, "
            " enabled=excluded.enabled, display_name=excluded.display_name, "
            " admission_output=excluded.admission_output, expanded_path=excluded.expanded_path, "
            " entry=excluded.entry, input_factors=excluded.input_factors, "
            " timeout_s=excluded.timeout_s, updated_at=excluded.updated_at",
            (
                model_id, args.model_version, 1, args.display_name, admission,
                str(Path(args.bundle or f"{model_id}/{args.model_version}")),
                ENTRY, None, None, now,
            ),
        )
        if admission:
            # D19：准入主模型唯一 —— 清掉其它模型的 admission_output
            conn.execute(
                "UPDATE model_registry SET admission_output = NULL, updated_at = ? "
                "WHERE model_id != ? AND admission_output IS NOT NULL",
                (now, model_id),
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
                f"{model_id}.{OUTPUT_NAME}", model_id, OUTPUT_NAME, args.label,
                args.display_order, "prob", None, 1, 1,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    print(
        f"已注册：model_id={model_id} version={args.model_version} "
        f"expanded_path={Path(args.bundle or f'{model_id}/{args.model_version}')} "
        f"列={model_id}.{OUTPUT_NAME}"
    )
    print(f"准入主模型：{admission or '（未改动）'}")
    print("提示：盘中改 model_version 会被 Runner 拒绝（D16），需重启 Runner；启停/新增下一轮生效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
