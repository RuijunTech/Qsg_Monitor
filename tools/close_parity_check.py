#!/usr/bin/env python3
"""盘后对拍工具（issue #58，非阻断）：日终因子段 vs 实时因子段 终值比对。

用法（收盘重放完成后，任意时间）::

    python tools/close_parity_check.py [--close-flink /dev/shm/qsg_factors_close.flink]
                                       [--live-flink /dev/shm/qsg_factors]
                                       [--report out.json]

比对规则：
- 键 = (signal, symbol)；数值字段逐一比对（math.isclose，rel 1e-9）；
- 只在一边存在的键、字段值不一致的键都计入报告；
- **非阻断**：有差异也 exit 0（供人工/上游判断），段读不到才 exit 2。

背景：日终 .so 与实时 .so 同名同逻辑、emit 时机不同（单次 vs 多次）。
对拍通过 = 回放链路与实时链路在同一日的终值一致（数据流不变式的实证）。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

SERVICE_ROOT = Path(__file__).resolve().parents[1] / "service"
sys.path.insert(0, str(SERVICE_ROOT))

from app.runner.factor_snapshot import FactorSnapshot, FactorSnapshotError  # noqa: E402


def _load(flink: Path) -> dict[tuple[str, str], dict[str, float]]:
    with FactorSnapshot(flink) as snapshot:
        reading = snapshot.read()
    out: dict[tuple[str, str], dict[str, float]] = {}
    for value in reading.values.values():
        payload = value.payload if isinstance(value.payload, dict) else {}
        fields = payload.get("values")
        flat: dict[str, float] = {}
        if isinstance(fields, dict):
            flat = {k: float(v) for k, v in fields.items()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)}
        elif isinstance(fields, list):
            for item in fields:
                if (isinstance(item, (list, tuple)) and len(item) == 2
                        and isinstance(item[1], (int, float))
                        and not isinstance(item[1], bool)):
                    flat[str(item[0])] = float(item[1])
        out[(value.signal, value.symbol)] = flat
    return out


def compare(close: dict, live: dict) -> dict:
    only_close = sorted(f"{s}\x00{sym}" for (s, sym) in close.keys() - live.keys())
    only_live = sorted(f"{s}\x00{sym}" for (s, sym) in live.keys() - close.keys())
    mismatches: list[dict] = []
    for key in sorted(close.keys() & live.keys()):
        c, l = close[key], live[key]
        for name in sorted(c.keys() | l.keys()):
            cv, lv = c.get(name), l.get(name)
            if cv is None or lv is None:
                mismatches.append({"signal": key[0], "symbol": key[1], "field": name,
                                   "close": cv, "live": lv, "kind": "missing_field"})
            elif not math.isclose(cv, lv, rel_tol=1e-9, abs_tol=1e-12):
                mismatches.append({"signal": key[0], "symbol": key[1], "field": name,
                                   "close": cv, "live": lv, "kind": "value"})
    return {
        "close_keys": len(close), "live_keys": len(live),
        "common_keys": len(close.keys() & live.keys()),
        "only_close": only_close, "only_live": only_live,
        "mismatches": mismatches,
        "ok": not (only_close or only_live or mismatches),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="日终 vs 实时因子终值对拍（非阻断）")
    parser.add_argument("--close-flink", default="/dev/shm/qsg_factors_close.flink")
    parser.add_argument("--live-flink", default="/dev/shm/qsg_factors")
    parser.add_argument("--report", default=None, help="差异报告 JSON 输出路径")
    args = parser.parse_args(argv)
    try:
        close = _load(Path(args.close_flink))
        live = _load(Path(args.live_flink))
    except (FactorSnapshotError, OSError) as exc:
        print(f"段读取失败（非阻断工具，人工排查）：{exc}", file=sys.stderr)
        return 2
    result = compare(close, live)
    print(json.dumps({k: v for k, v in result.items() if k != "mismatches"},
                     ensure_ascii=False, indent=1))
    print(f"mismatches: {len(result['mismatches'])}")
    for m in result["mismatches"][:20]:
        print("  ", m)
    if args.report:
        Path(args.report).write_text(
            json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    print("parity:", "OK" if result["ok"] else "DIFF（非阻断，请人工判断）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
