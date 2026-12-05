#!/usr/bin/env python3
"""replay-to.sh 的第 7 步：校验回放落点 + 打印 249 个参数。

独立成文件（不再用 heredoc）：heredoc 套在 `( cd ... && ... <<'PY' )` 里时，
bash 偶发把内容行当命令执行（实测报 `line 225: out:: command not found`），
拆成脚本文件后彻底避免这类解析问题。

用法::

    # 在 service/ 目录下（需要 .env.dev 已 source）
    python ../scripts/_replay_report.py <YYYYMMDD> <目标秒数> [股票代码]

不传股票代码时，自动挑「首板竞价表里封板概率最高」的那只。
退出码：0 = 全部对齐；1 = 有偏差（仍会打印参数）。
"""
from __future__ import annotations

import datetime
import os
import re
import sqlite3
import sys
from pathlib import Path

ANSI = re.compile(r"\x1b\[[0-9;]*m")

#: 报告打印/复现用的模型（= 线上 registry 的主模型 `limit_up_v3`，249 列）。
MODEL_ID = "limit_up_v3"


def hm(sec: float | None) -> str:
    return str(datetime.timedelta(seconds=int(sec))) if sec is not None else "-"


def tsec(text: str) -> float:
    h, m, s = text.split(":")[:3]
    return int(h) * 3600 + int(m) * 60 + float(s)


def _resolve_source(source: str) -> Path:
    """与 `runner/multi_main` 同口径：相对路径相对 `QSG_SHM_DIR`（默认 /dev/shm）。"""
    path = Path(source)
    if path.is_absolute():
        return path
    return Path(os.getenv("QSG_SHM_DIR", "").strip() or "/dev/shm") / path


def factor_segment(model_id: str) -> Path:
    """该模型实际吃的因子段（先看 `QSG_MODEL_FACTOR_SEGMENT`，再退回 `QSG_FACTOR_SEGMENT`）。"""
    for item in os.getenv("QSG_MODEL_FACTOR_SEGMENT", "").split(","):
        name, _, source = item.strip().partition("=")
        if name.strip() == model_id and source.strip():
            return _resolve_source(source.strip())
    return _resolve_source(os.getenv("QSG_FACTOR_SEGMENT", "").strip() or "qsg_factors")


def model_bundle(model_id: str) -> Path:
    """`<models_root>/<model_id>/<version>/model`（本脚本在 service/ 下跑）。"""
    explicit = os.getenv("QSG_REPLAY_MODEL_BUNDLE", "").strip()
    if explicit:
        return Path(explicit)
    root = os.getenv("QSG_MODELS_ROOT", "").strip()
    models_root = Path(root) if root else Path("models")
    candidates = sorted(p for p in (models_root / model_id).glob("*/model") if p.is_dir())
    if not candidates:
        raise SystemExit(f"找不到模型 bundle：{models_root / model_id}/*/model")
    return candidates[-1]


def main(argv: list[str]) -> int:
    date, target = argv[1], int(argv[2])
    symbol = argv[3] if len(argv) > 3 else ""
    aligned = True

    # ── 快照段 ──────────────────────────────────────────────────────────
    from app.persistence.snapshot_reader import MarketSnapshotReader

    seg = os.getenv("MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_agg_step1_snapshot")
    reader = MarketSnapshotReader(seg)
    snap = None
    if reader.open():
        ns = reader.market_time_ns()
        snap = (ns() if callable(ns) else ns) / 1e9
        reader.close()
    ok_snap = snap is not None and abs(snap - target) <= 120
    aligned &= ok_snap
    print(f"   快照段 market_time : {hm(snap):>8}   {'✓' if ok_snap else '✗ 目标 ' + hm(target)}")

    # ── 因子段（取后端日志最后一条进度） ────────────────────────────────
    log = Path(os.getenv("QSG_BACKEND_LOG", "../logs/backend-dev.log"))
    last = None
    if log.is_file():
        for line in reversed(log.read_text(errors="ignore").splitlines()):
            if "进度" in line:
                m = re.search(r"(?:tick_hwm|pos)=(\d\d:\d\d:\d\d)", ANSI.sub("", line))
                if m:
                    last = m.group(1)
                    break
    ok_factor = last is not None and abs(tsec(last) - target) <= 120
    aligned &= ok_factor
    print(f"   因子段末帧        : {last or '-':>8}   {'✓' if ok_factor else '✗ 目标 ' + hm(target)}")

    # ── 6 张表 + 打分 ──────────────────────────────────────────────────
    db = Path(os.getenv("IMMUTABLE_DB", "data/immutablev2.db"))
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    for table in ("first_board_auction_snapshot", "first_board_intraday_snapshot",
                  "consecutive_auction_snapshot", "consecutive_intraday_snapshot",
                  "capacity_mode_snapshot", "tipping_mode_snapshot"):
        n, mn, mx = conn.execute(
            f"SELECT COUNT(*), MIN(time), MAX(time) FROM {table} WHERE trade_date = ?",
            (date,),
        ).fetchone()
        over = bool(mx) and tsec(mx) > target + 120
        aligned &= not over
        print(f"   {table:32s} {n:>4} 行  [{mn}, {mx}]{'  ⚠ 超出目标' if over else ''}")
    n_score = conn.execute(
        "SELECT COUNT(*) FROM model_score_latest WHERE trade_date = ?", (date,)
    ).fetchone()[0]
    print(f"   model_score_latest 今日       {n_score:>4} 行  "
          f"{'✓' if n_score >= 10448 else '⚠ 未满（5224×2）'}")

    # ── 自动挑票 ───────────────────────────────────────────────────────
    if not symbol:
        pick_sql = """
            SELECT s.ts_code FROM {table} s
            JOIN model_score_latest v
              ON v.ts_code = s.ts_code AND v.trade_date = s.trade_date
             AND v.model_id = ? AND v.output_name = 'seal_prob'
            WHERE s.trade_date = ?
            ORDER BY v.value DESC LIMIT 1
        """
        for table in ("first_board_auction_snapshot", "first_board_intraday_snapshot",
                      "consecutive_auction_snapshot", "consecutive_intraday_snapshot"):
            row = conn.execute(pick_sql.format(table=table), (date, MODEL_ID)).fetchone()
            if row:
                symbol = row[0]
                print(f"   自动选票: {symbol}（来自 {table}，封板概率最高的行）")
                break
    conn.close()

    # ── 249 个参数 ─────────────────────────────────────────────────────
    if not symbol:
        print("   ⚠ 看板里没有可用的票，跳过 249 参数")
        return 0 if aligned else 1

    from app.models.pkl249 import OUT_SEAL_PROB, load_model
    from app.runner.factor_snapshot import FactorSnapshot
    from app.runner.pipeline import _group_by_symbol
    from app.score.pkl249 import FEATURE_NAMES, SPECS, resolve

    segment = factor_segment(MODEL_ID)
    with FactorSnapshot(str(segment)) as snap_reader:
        reading = snap_reader.read()
    row = _group_by_symbol(reading).get(symbol, {})
    vec = [resolve(spec, row) for spec in SPECS]
    nan = sum(1 for v in vec if v != v)

    print(f"\n   === {symbol} 249 个参数（因子段 {segment}，{len(reading.values)} 槽，"
          f"非空 {len(SPECS) - nan}/{len(SPECS)}）===")
    print(f"   {'#':>3} {'huaxin':<12} {'信号':<22} {'字段':<44} {'值':>14s}  备注")
    for i, (spec, feature, value) in enumerate(zip(SPECS, FEATURE_NAMES, vec)):
        note = f"段:{spec.signal}" if any(k in row for k in spec.row_keys) else "段内无此键"
        shown = "NaN" if value != value else f"{value:.6g}"
        print(f"   {i:>3} {feature:<12} {spec.signal:<22} {spec.name:<44} {shown:>14}  {note}")

    # 与看板对照：直接走线上模型入口（含覆盖率闸门），复现出的就是 Runner 喂进去的那一份
    seal = None
    try:
        model = load_model(model_bundle(MODEL_ID))
        for item in model.predict([row], trade_date=date):
            if item.get("ts_code") == symbol:
                seal = float(item[OUT_SEAL_PROB])
    except Exception as exc:  # noqa: BLE001 - 报告脚本，模型不可用不该中断落点校验
        print(f"   ⚠ 模型出分失败：{exc}")
    print(f"\n   复现: seal_prob={seal:.6f}" if seal is not None else "\n   复现: 未出分（覆盖率不足或模型不可用）")

    # 与看板实际值对照（同一条 db 里的最新一轮）
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    board = dict(conn.execute(
        "SELECT output_name, value FROM model_score_latest "
        "WHERE trade_date = ? AND ts_code = ? AND model_id = ?", (date, symbol, MODEL_ID)
    ))
    conn.close()
    if board.get(OUT_SEAL_PROB) is not None:
        print(f"   看板: seal_prob={board[OUT_SEAL_PROB]:.6f}")
        if seal is not None:
            aligned &= abs(board[OUT_SEAL_PROB] - seal) < 1e-6

    print("\n   " + ("全部对齐 ✓" if aligned else "有偏差，见上面的 ⚠"))
    return 0 if aligned else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
