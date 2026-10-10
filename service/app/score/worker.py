"""打分 worker（独立进程）：读因子共享内存段 → 模型预测 → UPSERT strategy_score。

设计（见与会话讨论）：
- **独立进程**：不依赖 Qsg_Monitor service 进程内的 factor_store，直接按自己的游标读
  因子共享内存段（`/dev/shm/qsg_factors_*`，SeqSegment 布局）。
- **模型来自 limit_up.pyz 的解包缓存**：把 `~/.cache/limit_up_pyz/<sha16>/` 插到
  `sys.path` 前部，pandas/numpy/xgboost 与 `limit_up` 包都从缓存取，**不污染 service venv**。
- 每 `--interval` 秒一轮：增量读段 → 维护 latest`{(signal, symbol) → frame}` →
  选出 65 个建模数值列齐全的行（即已涨停且竞价/委托因子也有值的股票）→ 预测 →
  UPSERT（strategy_id 写空串，按 `(trade_date, ts_code, '')` 主键幂等）。
- 个别列可配「缺失默认值」（见 `DEFAULT_MISSING_FIELDS`）：信号当天一条都没产出时，
  用默认值补齐再打分，避免一个信号卡住导致全市场无可打分、看板两列恒空。
- **全量预测、池内落库**：`next_open_to_limit_rank` 是「每日截面排名分」，必须在**全部**
  可打分标的上算，才能得到真正的截面排名；算完再按 board 可见池过滤要写库的行。
- 检测段被重建（flink unique_id 变化）→ 关旧 mmap、重置游标、清空 latest。

输出映射：`score ← next_open_to_limit_rank`、`seal_prob ← prob_limit_close`。
"""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterable
from zoneinfo import ZoneInfo

logger = logging.getLogger("score_worker")

CST = ZoneInfo("Asia/Shanghai")


# --------------------------------------------------------------------------- #
# pyz 解包与模型加载
# --------------------------------------------------------------------------- #
def model_cache_dir(pyz: Path) -> Path:
    """与 limit_up.pyz 的 __main__.py 同算法：sha256(pyz)[:16] 作缓存目录名。"""
    key = hashlib.sha256(pyz.read_bytes()).hexdigest()[:16]
    return Path.home() / ".cache" / "limit_up_pyz" / key


def ensure_extracted(pyz: Path) -> Path:
    """确保 pyz 已解包（缺 .ready 时跑一次 --show-contract 触发自解包）。"""
    cache = model_cache_dir(pyz)
    if not (cache / ".ready").exists():
        logger.info("首次运行：解包 %s → %s", pyz, cache)
        subprocess.run([sys.executable, str(pyz), "--show-contract"], check=True)
    return cache


def load_model_and_required(pyz: Path) -> tuple[Any, list[str]]:
    """加载模型（进程内缓存）并返回「原始因子表必须提供的数值列」（= 77 特征 − 12 交叉）。

    这些列齐全的行才可能预测成功；缺失的行由模型 skip。
    """
    cache = ensure_extracted(pyz)
    sys.path.insert(0, str(cache))
    os.environ.setdefault("LIMIT_UP_MODEL_DIR", str(cache / "model"))
    from limit_up.predict import get_model  # noqa: PLC0415
    from limit_up.preprocess import CROSS_FEATURE_NAMES  # noqa: PLC0415

    model = get_model()
    cross = set(CROSS_FEATURE_NAMES)
    required = [c for c in model.feature_names if c not in cross]
    return model, required


def make_predict_fn(model: Any) -> Callable[[list[dict]], list[tuple[str, float, float]]]:
    """把模型包成 `rows(list[dict]) → [(symbol, score, seal_prob)]`（内部用 pandas）。

    `score` 取 `next_open_to_limit_rank`（每日截面排名分 [0,100]）：它是
    `next_open_to_limit_gain` 的单调变换，但把高度集中的涨幅分摊成日内等间隔刻度，
    更适合看板展示；两者日内排序完全一致。
    """
    import pandas as pd  # noqa: PLC0415  （来自 pyz 缓存）

    def _predict(rows: list[dict]) -> list[tuple[str, float, float]]:
        df = pd.DataFrame(rows)
        out = model.predict(df, skip_invalid=True)
        if len(out) != len(df):
            logger.warning("预测行数与输入不符：in=%d out=%d（模型 skip 了缺失行）", len(df), len(out))
        return [
            (str(r["symbol"]), float(r["next_open_to_limit_rank"]), float(r["prob_limit_close"]))
            for _, r in out.iterrows()
        ]

    return _predict


# --------------------------------------------------------------------------- #
# 纯函数（可单测，不依赖 pandas/模型）
# --------------------------------------------------------------------------- #
def update_latest(latest: dict[tuple[str, str], dict], frames: Iterable[dict]) -> int:
    """把一批帧并入 latest（同键覆盖），返回帧数。"""
    n = 0
    for f in frames:
        name = f.get("name")
        symbol = f.get("symbol")
        if not name or not symbol:
            continue
        latest[(name, symbol)] = f
        n += 1
    return n


def _field(frame: dict, field: str) -> float | None:
    for k, v in frame.get("values", []):
        if k == field:
            try:
                return float(v)
            except (TypeError, ValueError):
                return None
    return None


# ── 「0 = 未算出」占位开关（占位实现，待语义确认后填充）─────────────────────────
# 背景（已实测，见 tests/test_score_worker.py::test_zero_is_a_valid_value）：
#   `0` 是**合法**因子值——`build_rows` 只把 None / 字段缺失 / 信号缺失 / 不可转 float
#   判为「不完整」，`0` 与负数一律放行；模型侧 `missing_feature_mask` 也只认 NaN
#   （`isna()`）。因此若某个因子上游没算出来时用 `0` 占位（而不是不输出），模型会把它
#   当真实信号吃进去，得分**静默失真**、不会报缺失。
#
# 现状：默认空集合 → 行为与既有完全一致（0 仍按真实值处理）。
# TODO(占位): 与因子作者确认后，把「用 0 表示没算出来」的列填进这里（或经 env
#   QSG_PLACEHOLDER_ZERO_FIELDS 传入，逗号分隔、写全列名，如
#   `limit_up_cancel.sell_cancel_count`）。届时这些列的 0 视同缺失 → 判为不完整、不打分。
PLACEHOLDER_ZERO_FIELDS: frozenset[str] = frozenset(
    f.strip()
    for f in os.getenv("QSG_PLACEHOLDER_ZERO_FIELDS", "").split(",")
    if f.strip()
)


def is_placeholder(column: str, value: float | None) -> bool:
    """该列的 `value` 是否应视为「占位/未算出」而非真实值。

    占位实现：目前只认 `PLACEHOLDER_ZERO_FIELDS` 里列出的列、且值恰为 0 的情形；集合
    为空时**恒为 False**（不影响既有行为）。待语义确认后在此补充规则。
    """
    return value == 0.0 and column in PLACEHOLDER_ZERO_FIELDS


# ── 缺失列默认值（让打分链路在个别信号长期不产出/被挤掉时继续跑）─────────────────
# 背景：
#   1. `tw_active_order_flow_decay10m` 只在 09:31 的首个 timer 切片产出一笔，依赖行情
#      水位线推进。若该信号当天一条都没有（水位线卡住 / 信号未加载），全市场都会因缺这
#      3 列被判「不完整」→ 整个交易日无人可打分、`strategy_score` 为空、看板两列恒空。
#   2. `auction_metrics_0920` 09:20 只写一次，是因子快照表里 ver 最小的一批；线性探测
#      探测失败时「覆盖最旧槽」，会被高频重写的 `limit_up_*` 挤掉（实测约 10% 标的）。
#      这类标的全天也凑不齐 65 列 → 永远不打分（如 301035.SZ）。
# 约定：这里列出的列**缺失（None）时**用给定默认值补齐再参与打分；信号真的输出了值
#   （含 0 / 负数）则原样使用，不做覆盖。
# 默认覆盖「缺省即中性」的 tw 三列 + 竞价三列（均为 0）；
# 可用 env `QSG_DEFAULT_MISSING_FIELDS`（`列名=值,列名=值`）整体覆盖，传空串=关闭。
# 注意：竞价三列给 0 只是为了让被挤掉的标的能出分，属于**失真兜底**；
#   根治应修 `hlib_rs/src/qsg-signal-live/src/factor_table.rs` 的挤槽策略（扩槽/分区）。
_BUILTIN_DEFAULT_MISSING_FIELDS: dict[str, float] = {
    "tw_active_order_flow_decay10m.value": 0.0,
    "tw_active_order_flow_decay10m.tw_buy": 0.0,
    "tw_active_order_flow_decay10m.tw_sell": 0.0,
    "auction_metrics_0920.value": 0.0,
    "auction_metrics_0920.matched_amount": 0.0,
    "auction_metrics_0920.unmatched_amount": 0.0,
}


def parse_default_missing(raw: str | None) -> dict[str, float]:
    """解析 `列名=值,列名=值`；空/None → `{}`；无法解析的片段忽略。"""
    out: dict[str, float] = {}
    for item in (raw or "").split(","):
        name, sep, value = item.partition("=")
        name = name.strip()
        if not sep or not name:
            continue
        try:
            out[name] = float(value)
        except ValueError:
            continue
    return out


_DEFAULT_MISSING_ENV = os.getenv("QSG_DEFAULT_MISSING_FIELDS")
DEFAULT_MISSING_FIELDS: dict[str, float] = (
    parse_default_missing(_DEFAULT_MISSING_ENV)
    if _DEFAULT_MISSING_ENV is not None
    else dict(_BUILTIN_DEFAULT_MISSING_FIELDS)
)


def build_rows(
    latest: dict[tuple[str, str], dict], trade_date: str, required_cols: Iterable[str]
) -> tuple[list[dict], int]:
    """按 symbol 汇总 latest，输出 `date/symbol + 全部必需数值列` 齐全的行。

    返回 `(rows, incomplete_symbols)`；缺任一必需列的 symbol 计入 incomplete（会被模型 skip）。
    """
    per_symbol: dict[str, dict[str, dict]] = {}
    for (name, symbol), frame in latest.items():
        per_symbol.setdefault(symbol, {})[name] = frame

    req = list(required_cols)
    parsed = [(c, *c.split(".", 1)) for c in req]  # (列名, 信号名, 字段名)
    rows: list[dict] = []
    incomplete = 0
    for symbol, signals in per_symbol.items():
        row: dict[str, Any] = {"date": int(trade_date), "symbol": symbol}
        ok = True
        for col, name, field in parsed:
            frame = signals.get(name)
            value = _field(frame, field) if frame else None
            if value is None:
                value = DEFAULT_MISSING_FIELDS.get(col)  # 信号未产出 → 用配置的默认值补齐
            if value is None or is_placeholder(col, value):
                ok = False
                break
            row[col] = value
        if ok:
            rows.append(row)
        else:
            incomplete += 1
    return rows, incomplete


def upsert_scores(
    db_path: str,
    trade_date: str,
    strategy_id: str,
    preds: Iterable[tuple[str, float, float]],
) -> int:
    """UPSERT 到 strategy_score（主键 trade_date/ts_code/strategy_id，幂等）。

    `preds` = [(ts_code, score, seal_prob)]；`strategy_id` 用**空串**（不能用 NULL：
    SQLite 唯一索引里 NULL 互不相等，会插重复行）。
    """
    now = datetime.now(CST).isoformat(timespec="seconds")
    rows = [(trade_date, ts, strategy_id, score, seal_prob, now) for ts, score, seal_prob in preds]
    if not rows:
        return 0
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.executemany(
            "INSERT INTO strategy_score "
            "(trade_date, ts_code, strategy_id, score, seal_prob, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(trade_date, ts_code, strategy_id) DO UPDATE SET "
            "score=excluded.score, seal_prob=excluded.seal_prob, updated_at=excluded.updated_at",
            rows,
        )
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def segment_uid(flink: str) -> str | None:
    """读 flink 文件内容（真正的段 unique_id）；不存在返回 None。"""
    try:
        with open(flink) as f:
            return f.read().strip()
    except (FileNotFoundError, OSError):
        return None


# 打分区：board 页面能看到的行所存的 6 张 snapshot 表（并集 = 可见标的）
BOARD_TABLES = (
    "first_board_auction_snapshot",
    "first_board_intraday_snapshot",
    "consecutive_auction_snapshot",
    "consecutive_intraday_snapshot",
    "tipping_mode_snapshot",
    "capacity_mode_snapshot",
)


def board_pool(db_path: str, trade_date: str) -> set[str]:
    """当日 board 可见标的集合（6 张 snapshot 表 ts_code 并集）。

    表不存在/未就绪时跳过（返回可能为空的集合）；只读，不耦合 service 内存。
    """
    out: set[str] = set()
    try:
        conn = sqlite3.connect(db_path, timeout=30)
    except sqlite3.Error as exc:
        logger.warning("board_pool: 打开 %s 失败 %s", db_path, exc)
        return out
    try:
        for t in BOARD_TABLES:
            try:
                out.update(
                    str(r[0])
                    for r in conn.execute(
                        f"SELECT DISTINCT ts_code FROM {t} WHERE trade_date = ?", (trade_date,)
                    )
                )
            except sqlite3.OperationalError:
                continue  # 表尚未建/已删
    finally:
        conn.close()
    return out


def process_cycle(
    latest: dict[tuple[str, str], dict],
    trade_date: str,
    required_cols: Iterable[str],
    predict_fn: Callable[[list[dict]], list[tuple[str, float, float]]],
    db_path: str,
    strategy_id: str = "",
    pool: Iterable[str] | None = None,
) -> dict[str, int]:
    """一轮：组行 → 预测 → 落库；返回统计（便于日志/测试）。

    `pool` 非空时：预测仍在**全量**行上做（截面排名需要），落库前只保留 pool 内的标的。
    `pool=None` 表示不过滤（全量落库）。
    """
    rows, incomplete = build_rows(latest, trade_date, required_cols)
    if not rows:
        return {"rows": 0, "incomplete": incomplete, "written": 0}
    if pool is not None:
        pool = set(pool)
        if not pool:  # 池为空（board 表未就绪）→ 无需预测/落库
            return {"rows": 0, "incomplete": incomplete, "written": 0}
    preds = predict_fn(rows)
    if pool is not None:
        preds = [p for p in preds if p[0] in pool]
    written = upsert_scores(db_path, trade_date, strategy_id, preds)
    return {"rows": len(rows), "incomplete": incomplete, "written": written}


# --------------------------------------------------------------------------- #
# 主循环
# --------------------------------------------------------------------------- #
def run(
    segment: str,
    trade_date: str,
    db_path: str,
    pyz: Path,
    interval: float,
    strategy_id: str = "",
    once: bool = False,
) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # service/ → import app.*
    from app.persistence.factor_table_reader import FactorTableReader  # noqa: PLC0415

    model, required_cols = load_model_and_required(pyz)
    predict_fn = make_predict_fn(model)
    logger.info(
        "打分 worker 启动 segment=%s trade_date=%s db=%s interval=%ss 必需列=%d",
        segment, trade_date, db_path, interval, len(required_cols),
    )

    reader = FactorTableReader(segment)
    last_uid: str | None = None
    last_sig: int | None = None
    last_pool: set[str] | None = None
    opened = False
    while True:
        uid = segment_uid(segment)
        if uid is None:
            logger.info("因子表未就绪：%s", segment)
            time.sleep(interval)
            continue
        if uid != last_uid:
            if opened:
                reader.close()
            opened = reader.open()
            last_uid = uid
            last_sig = None  # 段已变，指纹失效，强制重读
            logger.info("因子表（重）打开 uid=%s ok=%s", uid, opened)
        try:
            # 因子表自上一轮以来无任何写入、且 board 池未变 → 打分结果不变，
            # 跳过全量读+预测。signature() 只扫槽 ver（不解码 payload）；
            # board_pool() 是廉价查询（本循环原本每轮就调）。
            sig = reader.signature()
            pool = board_pool(db_path, trade_date)          # 落库范围：只写 board 可见的
            if sig >= 0 and sig == last_sig and pool == last_pool:
                if once:
                    return
                time.sleep(interval)
                continue
            table = reader.read_all()                       # {(signal, symbol): frame}
            # 预测用全量 table（截面排名需要），落库再按 pool 过滤
            stats = process_cycle(
                table, trade_date, required_cols, predict_fn, db_path, strategy_id, pool=pool
            )
            last_sig = sig  # 记录读前指纹：读期间的写入会让下轮指纹不同，自动重算
            last_pool = pool
            if table:
                logger.info(
                    "表内=%d 池=%d 可打分=%d 不完整=%d 写入=%d",
                    len(table), len(pool), stats["rows"], stats["incomplete"], stats["written"],
                )
        except Exception as exc:  # noqa: BLE001
            logger.warning("一轮失败：%s", exc)
        if once:
            return
        time.sleep(interval)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="score_worker", description="因子→得分/封板概率 worker")
    p.add_argument("--segment", default=os.getenv("QSG_FACTOR_SEGMENT", "/dev/shm/qsg_factors"))
    p.add_argument("--trade-date", required=True, help="交易日 YYYYMMDD（写入与预测的 date）")
    p.add_argument("--db", default=os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db"))
    p.add_argument("--pyz", default=os.getenv("QSG_SCORE_PYZ", "/home/liuhong/download/limit_up.pyz"))
    p.add_argument("--interval", type=float, default=float(os.getenv("QSG_SCORE_INTERVAL", "5")))
    p.add_argument("--strategy-id", default="", help="写入 strategy_score.strategy_id（默认空串）")
    p.add_argument("--once", action="store_true", help="只跑一轮后退出（测试/调试）")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    run(
        segment=args.segment, trade_date=args.trade_date, db_path=args.db,
        pyz=Path(args.pyz), interval=args.interval, strategy_id=args.strategy_id,
        once=args.once,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
