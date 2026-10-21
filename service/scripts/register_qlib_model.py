#!/usr/bin/env python3
"""注册 Qlib pipeline 模型（docs/design/score/multi-model-pred.md §12 + 实施决策）。

用法（service 目录下）::

    .venv/bin/python scripts/register_qlib_model.py \
        --bundle models/qlib_lgb_a/v1 \
        --model-id qlib_lgb_a --model-version v1 \
        --display-name "模型 A"

做的事：

1. 校验 bundle：``<bundle>/model/{pipeline.yaml, model.pkl}`` 存在；
2. 从 YAML 提取因子列（剥 ``$``、按序去重）；
3. **Q2 闸门**：因子列的信号部分（首个 ``.`` 之前）必须属于现有 8 因子
   （``FACTOR_NAMES``）——新因子单独立项，注册直接拒绝；
4. 加载校验（``load_model``；需要环境装 pyqlib/lightgbm，可用 ``--skip-load-check``）；
5. UPSERT ``model_registry``：入口固定 ``app.models.qlib_pipeline:load_model``，
   ``input_factors`` 为 YAML 提取的完整列名，``admission_output`` **强制为空**
   （Q5③：0.75 门槛语义不适用于原始预测值）；
6. UPSERT ``board_model_column``：``column_key=<model_id>.<output_name>``，
   label 默认「<display_name> 原始预测值」（Q4=a）。

注意：盘中改 ``model_version`` 会被 Runner 的 D16 守护拒绝，需重启 Runner 生效。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SERVICE_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SERVICE_DIR))

from app.models.qlib_pipeline import QlibPipelineError, extract_fields, load_model  # noqa: E402
from app.persistence.schema import init_immutable_db  # noqa: E402
from app.scoring.contracts import FACTOR_NAMES  # noqa: E402

ENTRY = "app.models.qlib_pipeline:load_model"
CST = ZoneInfo("Asia/Shanghai")
MAX_MODEL_ID_BYTES = 24  # 分数段帧字段上限（encode_text(model_id, 24)）


def _fail(msg: str) -> "NoReturn":  # type: ignore[name-defined]
    print(f"错误：{msg}", file=sys.stderr)
    raise SystemExit(1)


def _check_model_id(model_id: str) -> None:
    if not model_id:
        _fail("model_id 不能为空")
    if "." in model_id:
        _fail("model_id 不能包含 '.'（分数帧用 '.' 分隔 model_id 与 output_name）")
    if len(model_id.encode("utf-8")) >= MAX_MODEL_ID_BYTES:
        _fail(f"model_id 过长（UTF-8 需 < {MAX_MODEL_ID_BYTES} 字节）：{model_id!r}")


def _load_fields(bundle: Path) -> list[str]:
    import yaml

    cfg_path = bundle / "pipeline.yaml"
    try:
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        _fail(f"读取 pipeline.yaml 失败：{exc}")
    if not isinstance(cfg, dict):
        _fail("pipeline.yaml 顶层必须是映射")
    try:
        return extract_fields(cfg)
    except QlibPipelineError as exc:
        _fail(str(exc))


def _check_factor_scope(fields: list[str]) -> None:
    """Q2 闸门：首批只允许引用现有 8 因子的字段。"""
    allowed = set(FACTOR_NAMES)
    bad = sorted({f.split(".", 1)[0] for f in fields} - allowed)
    if bad:
        _fail(
            "以下因子不在现有 8 因子清单内（新因子需单独立项）："
            f"{bad}\n允许的信号：{list(FACTOR_NAMES)}"
        )


def _register(args: argparse.Namespace, fields: list[str]) -> None:
    db = Path(args.db)
    init_immutable_db(str(db))  # 幂等建表（生产库通常是现成的）
    now = datetime.now(CST).isoformat(timespec="seconds")
    label = args.label or f"{args.display_name or args.model_id} 原始预测值"
    column_key = f"{args.model_id}.{args.output_name}"
    conn = sqlite3.connect(str(db), timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        old = conn.execute(
            "SELECT model_version FROM model_registry WHERE model_id = ?", (args.model_id,)
        ).fetchone()
        if old and old[0] != args.model_version:
            print(
                f"警告：{args.model_id} 版本 {old[0]} → {args.model_version}；"
                "若 Runner 正在运行，盘中版本变更会被 D16 守护拒绝，需重启 Runner 才生效。"
            )
        conn.execute(
            "INSERT INTO model_registry "
            "(model_id, model_version, enabled, display_name, admission_output, "
            " expanded_path, entry, input_factors, timeout_s, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(model_id) DO UPDATE SET "
            "model_version=excluded.model_version, enabled=excluded.enabled, "
            "display_name=excluded.display_name, admission_output=excluded.admission_output, "
            "expanded_path=excluded.expanded_path, entry=excluded.entry, "
            "input_factors=excluded.input_factors, timeout_s=excluded.timeout_s, "
            "updated_at=excluded.updated_at",
            (
                args.model_id, args.model_version, 1 if args.enabled else 0,
                args.display_name or args.model_id,
                None,  # Q5③：原始预测值不得作准入门槛
                str(Path(args.bundle).resolve()), ENTRY,
                json.dumps(fields, ensure_ascii=False), args.timeout_s, now,
            ),
        )
        conn.execute(
            "INSERT INTO board_model_column "
            "(column_key, model_id, output_name, label, display_order, format, unit, "
            " sortable, enabled) VALUES (?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(column_key) DO UPDATE SET "
            "model_id=excluded.model_id, output_name=excluded.output_name, "
            "label=excluded.label, display_order=excluded.display_order, "
            "format=excluded.format, unit=excluded.unit, sortable=excluded.sortable, "
            "enabled=excluded.enabled",
            (
                column_key, args.model_id, args.output_name, label,
                args.display_order, "float:6", None, 1, 1 if args.enabled else 0,
            ),
        )
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        _fail(f"写库失败：{exc}")
    finally:
        conn.close()
    print(f"已注册 {args.model_id}（{args.model_version}）")
    print(f"  因子列（{len(fields)}）：{fields}")
    print(f"  入口：{ENTRY}")
    print(f"  看板列：{column_key}（label={label}）")
    if old:
        print("  已覆盖原有注册行")


def main(argv: list[str] | None = None) -> int:
    import os

    parser = argparse.ArgumentParser(description="注册 Qlib pipeline 模型")
    parser.add_argument("--db", default=os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db"),
                        help="immutable.db 路径（默认取 IMMUTABLE_DB）")
    parser.add_argument("--bundle", required=True,
                        help="模型目录 <models>/<model_id>/<version>（内含 model/）")
    parser.add_argument("--model-id", required=True)
    parser.add_argument("--model-version", default="v1")
    parser.add_argument("--display-name", default=None)
    parser.add_argument("--output-name", default="score")
    parser.add_argument("--label", default=None, help="看板列 label（默认「<display_name> 原始预测值」）")
    parser.add_argument("--display-order", type=int, default=200)
    parser.add_argument("--timeout-s", type=float, default=4.0)
    parser.add_argument("--disabled", dest="enabled", action="store_false", default=True)
    parser.add_argument("--skip-load-check", action="store_true",
                        help="跳过实际加载校验（环境未装 pyqlib/lightgbm 时用）")
    args = parser.parse_args(argv)

    _check_model_id(args.model_id)
    bundle = Path(args.bundle)
    if not bundle.is_dir():
        _fail(f"bundle 目录不存在：{bundle}")
    model_dir = bundle / "model"
    for required in ("pipeline.yaml", "model.pkl"):
        if not (model_dir / required).is_file():
            _fail(f"缺少 {model_dir / required}（bundle 必须为 <version>/model/{{pipeline.yaml,model.pkl}}）")
    fields = _load_fields(model_dir)
    _check_factor_scope(fields)
    if not args.skip_load_check:
        try:
            load_model(str(model_dir))
        except Exception as exc:  # noqa: BLE001 - 加载校验失败即拒绝注册
            _fail(f"模型加载校验失败（可 --skip-load-check 跳过）：{type(exc).__name__}: {exc}")
    _register(args, fields)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
