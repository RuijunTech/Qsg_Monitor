#!/usr/bin/env python3
"""直接采样 002086 的 seal_prob（不走 Runner/DB）。

每 0.5s 读一次因子段 → 取 002086 的 `signal.field` 宽表 → 249 模型预测 →
连同快照段的最新价/涨幅写 CSV。用于回放验证“+7% → 涨停”期间分值变化。
"""
from __future__ import annotations

import csv
import datetime
import os
import sys
import time

from app.models.pkl249 import load_model
from app.persistence.snapshot_reader import MarketSnapshotReader
from app.runner.factor_snapshot import FactorSnapshot, FactorSnapshotError
from app.runner.pipeline import _group_by_symbol
from app.score.pkl249.assemble import feature_row


def hms(sec: float | None) -> str:
    if sec is None or sec <= 0:
        return ""
    return str(datetime.timedelta(seconds=int(sec)))


def main(argv: list[str]) -> int:
    seg, snap_seg, model_dir, code = argv[1], argv[2], argv[3], argv[4]
    out_csv, target_sec, timeout = argv[5], int(argv[6]), float(argv[7])

    model = load_model(model_dir)
    reader = MarketSnapshotReader(snap_seg)
    if not reader.open():
        print("sampler: 快照段不可用", file=sys.stderr)
        return 2

    fs = None
    t0 = time.time()
    while time.time() - t0 < 120:
        try:
            fs = FactorSnapshot(seg)
            break
        except FactorSnapshotError:
            time.sleep(0.5)
    if fs is None:
        print("sampler: 因子段不可用", file=sys.stderr)
        return 2

    targets = {code, code.split(".")[0]}
    last_key = None
    n = 0
    with open(out_csv, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow([
            "wall_time", "market_time", "price", "pct_chg", "upper_limit",
            "seal_prob", "ts_event", "coverage",
        ])
        while time.time() - t0 < timeout:
            ns = reader.market_time_ns()
            snaps = reader.read_snapshots()
            snap = next((v for k, v in snaps.items() if k in targets), {}) or {}
            try:
                reading = fs.read()
                grouped = _group_by_symbol(reading)
            except Exception as exc:  # noqa: BLE001
                print(f"sampler: 读因子段失败：{exc}", file=sys.stderr)
                time.sleep(0.5)
                continue
            row = next((grouped[k] for k in targets if k in grouped), None)
            score = None
            ts_event = None
            coverage = 0
            if row:
                ts_event = row.get("ts_event")
                try:
                    out = model.predict([row], 20261204)
                    if out:
                        score = out[0].get("seal_prob")
                except Exception as exc:  # noqa: BLE001
                    print(f"sampler: predict 失败：{exc}", file=sys.stderr)
                coverage = sum(1 for v in feature_row(row) if v == v)
            writer.writerow([
                datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3],
                hms(ns / 1e9) if ns else "",
                snap.get("price"), snap.get("pct_chg"), snap.get("upper_limit"),
                score, ts_event, coverage,
            ])
            fh.flush()
            n += 1
            key = (score, ts_event)
            if key != last_key:
                print(
                    f"sampler: {hms(ns / 1e9)} price={snap.get('price')} "
                    f"pct={snap.get('pct_chg')} seal_prob={score} ts_event={ts_event} "
                    f"coverage={coverage}/249",
                    flush=True,
                )
                last_key = key
            if ns and ns / 1e9 >= target_sec and n > 4:
                break
            time.sleep(0.5)

    fs.close()
    reader.close()
    print(f"sampler: 采样 {n} 行 → {out_csv}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
