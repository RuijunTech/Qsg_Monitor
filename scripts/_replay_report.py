#!/usr/bin/env python3
"""replay-to.sh 的第 7 步：校验回放落点 + 打印 84 个参数。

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


def hm(sec: float | None) -> str:
    return str(datetime.timedelta(seconds=int(sec))) if sec is not None else "-"


def tsec(text: str) -> float:
    h, m, s = text.split(":")[:3]
    return int(h) * 3600 + int(m) * 60 + float(s)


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
             AND v.model_id = 'limit_up_v2' AND v.output_name = 'seal_prob'
            WHERE s.trade_date = ?
            ORDER BY v.value DESC LIMIT 1
        """
        for table in ("first_board_auction_snapshot", "first_board_intraday_snapshot",
                      "consecutive_auction_snapshot", "consecutive_intraday_snapshot"):
            row = conn.execute(pick_sql.format(table=table), (date,)).fetchone()
            if row:
                symbol = row[0]
                print(f"   自动选票: {symbol}（来自 {table}，封板概率最高的行）")
                break
    conn.close()

    # ── 84 个参数 ──────────────────────────────────────────────────────
    if not symbol:
        print("   ⚠ 看板里没有可用的票，跳过 84 参数")
        return 0 if aligned else 1

    import numpy as np

    from app.models.pkl_booster import load_model, raw_predict
    from app.runner.factor_snapshot import FactorSnapshot
    from app.runner.pipeline import _group_by_symbol
    from app.score.pkl84 import SPECS, feature_row
    from app.score.pkl84.assemble import to_qlib_code
    from app.score.pkl84.daily_block import build_block

    with FactorSnapshot("/dev/shm/qsg_factors_step1") as snap_reader:
        reading = snap_reader.read()
    row = _group_by_symbol(reading).get(symbol, {})
    daily = build_block(date).get(to_qlib_code(symbol)) or {}
    vec = feature_row(row, daily)
    nan = sum(1 for v in vec if v != v)

    print(f"\n   === {symbol} 84 个参数（因子段 {len(reading.values)} 槽，非空 {84 - nan}/84）===")
    print(f"   {'#':>3} {'列名':46s} {'来源':5s} {'值':>15s}  备注")
    for i, (spec, value) in enumerate(zip(SPECS, vec)):
        if spec.source == "shm":
            key = next((k for k in spec.row_keys if k in row), spec.row_keys[0])
            note = f"段:{key.split('.', 1)[1]}" if key in row else "段内无此键"
            if spec.divisor:
                num = row.get(key)
                den = daily.get(spec.divisor)
                note = f"{num:.0f} ÷ {den:.0f}" if num is not None and den else "分母缺失"
        else:
            note = "日线块" if spec.name in daily else "日线块无此列"
        shown = "NaN" if value != value else f"{value:.6g}"
        print(f"   {i:>3} {spec.name:46s} {spec.source:5s} {shown:>15s}  {note}")

    clf = load_model("models/limit_up_v2/v1/model/limit_up_b0_clf.pkl", output_name="p")
    reg = load_model("models/limit_up_v2/v1/model/limit_up_b0_reg.pkl",
                     output_name="p", transform="raw")
    matrix = np.array([vec], dtype="float64")
    # 统一走 raw_predict：LightGBM 吃 numpy、XGBoost 3.x 只吃 DMatrix/inplace_predict。
    seal = float(raw_predict(clf.booster, matrix)[0])
    score = float(raw_predict(reg.booster, matrix)[0])
    print(f"\n   复现: seal_prob={seal:.6f}  score={score:.6f}")

    # 与看板实际值对照（同一条 db 里的最新一轮）
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    board = dict(conn.execute(
        "SELECT output_name, value FROM model_score_latest "
        "WHERE trade_date = ? AND ts_code = ? AND model_id = 'limit_up_v2'", (date, symbol)
    ))
    conn.close()
    if board:
        print(f"   看板: seal_prob={board.get('seal_prob'):.6f}  score={board.get('score'):.6f}"
              if board.get("seal_prob") is not None else "")
        if board.get("seal_prob") is not None:
            aligned &= abs(board["seal_prob"] - seal) < 1e-6

    print("\n   " + ("全部对齐 ✓" if aligned else "有偏差，见上面的 ⚠"))
    return 0 if aligned else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
