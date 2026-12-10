#!/usr/bin/env python3
"""回放实验：每 0.5s 采样 002086 的「行情价/涨幅 + seal_prob」。

用法（在 service/ 目录下，已 source .env.dev）::

    python ../scripts/_exp_002086_poll.py <date> <ts_code> <out.csv> <target_sec> <timeout_s>

输出列::

    wall_time, market_time, tick_ns, price, pct_chg, upper_limit, seal_prob, input_ts, produced_at

内存口径：只 mmap 快照段（全市场槽，几 MB），每轮 `read_snapshots()` 仅按
已注册股票数扫描（本实验 --symbols 只注册 002086，等同单槽）；DB 只按
(trade_date, ts_code) 主键读一行。不读任何大日志。
"""
from __future__ import annotations

import csv
import datetime
import os
import sqlite3
import sys
import time

from app.persistence.snapshot_reader import MarketSnapshotReader


def hms(sec: float | None) -> str:
    if sec is None or sec <= 0:
        return ""
    return str(datetime.timedelta(seconds=int(sec)))


def main(argv: list[str]) -> int:
    date, ts_code, out_path = argv[1], argv[2], argv[3]
    target_sec = int(argv[4])
    timeout = float(argv[5])

    seg = os.getenv("MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_agg_step1_snapshot")
    db = os.getenv("IMMUTABLE_DB", "data/immutablev2.db")

    reader = MarketSnapshotReader(seg)
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)

    # 等快照段出现（后端启动后由宿主建段）
    opened = False
    t0 = time.time()
    while time.time() - t0 < 90:
        if not opened or reader.market_time_ns() == 0:
            reader.close()
            opened = reader.open()
        if opened and reader.market_time_ns() > 0:
            break
        time.sleep(0.5)
    if not opened:
        print("poll: 快照段不可用", file=sys.stderr)
        return 2

    fields = [
        "wall_time", "market_time", "tick_ns", "price", "pct_chg",
        "upper_limit", "seal_prob", "input_ts", "produced_at",
    ]
    last_score_key = None
    n = 0
    with open(out_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(fields)
        while time.time() - t0 < timeout:
            ns = reader.market_time_ns()
            snaps = reader.read_snapshots()
            snap = snaps.get(ts_code) or {}
            row = conn.execute(
                "SELECT value, input_ts, produced_at FROM model_score_latest "
                "WHERE trade_date=? AND ts_code=? AND model_id='limit_up_v3' "
                "AND output_name='seal_prob'",
                (date, ts_code),
            ).fetchone()
            score, input_ts, produced_at = row if row else (None, None, None)
            tick_ns = snap.get("tick_time_ns") or 0
            writer.writerow([
                datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3],
                hms(ns / 1e9) if ns else "",
                hms(tick_ns / 1e9) if tick_ns else "",
                snap.get("price"),
                snap.get("pct_chg"),
                snap.get("upper_limit"),
                score,
                input_ts,
                produced_at,
            ])
            fh.flush()
            n += 1
            key = (score, input_ts)
            if key != last_score_key:
                print(
                    f"poll: {hms(ns / 1e9)} price={snap.get('price')} "
                    f"pct={snap.get('pct_chg')} seal_prob={score} input_ts={input_ts}",
                    flush=True,
                )
                last_score_key = key
            if ns and ns / 1e9 >= target_sec and n > 4:
                break
            time.sleep(0.5)

    reader.close()
    conn.close()
    print(f"poll: 采样 {n} 行 → {out_path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
