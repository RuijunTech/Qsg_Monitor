#!/usr/bin/env python3
"""用当日 MDBX 的 raw tick 重建 `limit_up_first_log` 的「首次触板 / 首次炸板」行。

## 为什么需要

`live_audit` 是**逐 tick 实时判定**的：它只在 `_consume_tick` 收到 tick 的那一刻
推进状态机，没有「回补历史」的能力。所以当天忘了开 `QSG_SCORE_AUDIT=1`，
事件就永久丢了——重启 live_audit 也不会再收到已经过去的 tick。

本工具把同一天的 MDBX 用 `qsg-signal-live --catchup --tick-out` 全速重放一遍
（实测全天 154 万条 tick、单个信号约 2 秒），用与 `live_audit` **完全相同**的
状态机（`app.audit.live_audit.classify_tick`）重建事件，再走同一个写库函数
`write_limit_up_log`（`INSERT OR IGNORE`，按 `(trade_date, ts_code, event_type)` 幂等）。

只写**事件元数据**（`eval_mode='event'`，分数/249 参数为空）。收盘后仍由
`close_main` 阶段 1.5 或 `tools/backfill_limit_up_log.py` 用该日冻结因子段填充。

## 用法

    service/.venv/bin/python tools/backfill_limit_up_events_from_ticks.py \
        --date 20261211 --dry-run
    service/.venv/bin/python tools/backfill_limit_up_events_from_ticks.py \
        --date 20261211

    # 已经导出过 tick 流（每行一个 tick JSON）时，跳过重放
    service/.venv/bin/python tools/backfill_limit_up_events_from_ticks.py \
        --date 20261211 --tick-jsonl /tmp/ticks_20261211.jsonl

口径与 `live_audit` 一致：

- 窗口 `[--start-time, --end-time)`，默认 `09:30:00 ~ 14:57:00`（竞价两头都不算）；
- 首次 `price >= upper_limit - 1e-6` → `first_touch`；
- 首次触板后第一次 `price < upper_limit - 1e-6` → `first_break`；之后 latch DONE；
- 不看 `bid_v1`（因此「触板未封、秒回落」也会记 `first_break`）；
- `price <= 0` / `upper_limit <= 0` 的脏 tick 不参与。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVICE_ROOT = REPO_ROOT / "service"
sys.path.insert(0, str(SERVICE_ROOT))

from app.audit.live_audit import (  # noqa: E402
    PHASE_IDLE,
    _clean,
    _num,
    _relative_gain_ratio,
    classify_tick,
)
from app.persistence.limit_up_log import (  # noqa: E402
    EVENT_FIRST_BREAK,
    EVENT_FIRST_TOUCH,
    write_limit_up_log,
)
from app.quote.codes import to_ts_code  # noqa: E402

_TZ = timezone(timedelta(hours=8))

DEFAULT_DB = os.getenv("IMMUTABLE_DB", str(SERVICE_ROOT / "data" / "immutablev2.db"))
DEFAULT_DB_ROOT = os.getenv("QUOTE_MDBX_ROOT", "/srv/quote/data")
DEFAULT_BIN = os.getenv(
    "QSG_SIGNAL_LIVE_BIN",
    str(REPO_ROOT.parent / "qsg-aggregation" / "target" / "release" / "qsg-signal-live"),
)
DEFAULT_SIGNAL = str(REPO_ROOT / "score_so" / "1204" / "libuz_features.so")
DEFAULT_MODEL_ID = "limit_up_v3"
DEFAULT_MODEL_VERSION = "v1"
DEFAULT_MODEL_OUTPUT = "seal_prob"


# ── tick 流 ──────────────────────────────────────────────────────────────


def _iter_tick_lines_from_host(
    *,
    bin_path: str,
    db_root: str,
    trade_date: str,
    signal: str,
    segment: str,
    tick_out_max: Optional[int] = None,
) -> Iterator[str]:
    """跑一次全速 catchup 重放，逐行 yield stdout 的 tick JSON。"""
    cmd = [
        bin_path,
        "--db-root", db_root,
        "--date", trade_date,
        "--segment", segment,
        "--slots", "4096",
        "--slot-size", "4096",
        "--status-ms", "0",
        "--catchup",
        "--speed", "0",
        "--tick-out",
        "--close-tick-time", "15:00:00",
        "--signal", signal,
    ]
    if tick_out_max:
        cmd += ["--tick-out-max", str(tick_out_max)]
    print(f"[scan] 重放：{' '.join(cmd)}", file=sys.stderr)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            if line:
                yield line
    finally:
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
        err = proc.stderr.read() if proc.stderr is not None else ""
        if proc.returncode not in (0, None) and err:
            print(f"[scan] 重放进程 rc={proc.returncode}：{err[-2000:]}", file=sys.stderr)


def _iter_tick_lines_from_file(path: str) -> Iterator[str]:
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield line


# ── 元数据 ───────────────────────────────────────────────────────────────


def _load_names(db_path: str) -> dict[str, str]:
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=10)
        try:
            rows = conn.execute(
                "SELECT ts_code, name FROM stock_basic "
                "WHERE name IS NOT NULL AND name != ''"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        print(f"[scan] 读 stock_basic 名称失败：{exc}", file=sys.stderr)
        return {}
    return {str(code): str(name) for code, name in rows}


def _record_from_tick(
    *,
    trade_date: str,
    event_type: str,
    tick: Mapping[str, Any],
    names: Mapping[str, str],
) -> dict[str, Any]:
    """与 ``live_audit.LiveAudit._process_limit`` 同口径的事件元数据行。"""
    code = str(tick.get("code") or "")
    try:
        ts_code = to_ts_code(code)
    except ValueError:
        ts_code = code
    price = _num(tick.get("price"))
    pre_close = _num(tick.get("pre_close"))
    upper = _num(tick.get("upper_limit"))
    pct_chg = None
    if price is not None and pre_close and pre_close > 0:
        pct_chg = round((price / pre_close - 1) * 100, 2)
    now = datetime.now(_TZ).isoformat()
    return {
        "event_type": event_type,
        "trade_date": trade_date,
        "ts_code": ts_code,
        "name": names.get(ts_code, ""),
        "tick_time": str(tick.get("time") or ""),
        "price": price,
        "pre_close": pre_close,
        "upper_limit": upper,
        "pct_chg": pct_chg,
        "relative_gain_ratio": _relative_gain_ratio(price, pre_close, upper),
        "open": _num(tick.get("open")),
        "high": _num(tick.get("high")),
        "low": _num(tick.get("low")),
        "amount": _num(tick.get("acc_turover")),
        "bid_p1": _num(tick.get("bid_p1")),
        "bid_v1": _clean(tick.get("bid_v1")),
        "ask_p1": _num(tick.get("ask_p1")),
        "ask_v1": _clean(tick.get("ask_v1")),
        "model_id": DEFAULT_MODEL_ID,
        "model_version": DEFAULT_MODEL_VERSION,
        "score_output": DEFAULT_MODEL_OUTPUT,
        "score": None,
        "feature_ts_event_ns": None,
        "feature_count": 0,
        "feature_missing": 0,
        "features": None,
        "eval_mode": "event",
        "logged_at": now,
        "eval_at": now,
    }


# ── 扫描 ─────────────────────────────────────────────────────────────────


def scan(
    *,
    lines: Iterable[str],
    trade_date: str,
    start_time: str,
    end_time: str,
    names: Mapping[str, str],
) -> tuple[list[dict[str, Any]], int, int]:
    """跑状态机。返回 (事件行, 读到的 tick 数, 事件窗口内的 tick 数)。"""
    phases: dict[str, str] = {}
    events: list[dict[str, Any]] = []
    total = 0
    in_window = 0
    for line in lines:
        if not line.startswith('{"code"'):
            continue
        try:
            tick = json.loads(line)
        except json.JSONDecodeError:
            continue
        total += 1
        code = str(tick.get("code") or "")
        if not code:
            continue
        tick_time = str(tick.get("time") or "")
        if start_time <= tick_time < end_time:
            in_window += 1
        phase, kind = classify_tick(
            phase=phases.get(code, PHASE_IDLE),
            price=tick.get("price"),
            upper_limit=tick.get("upper_limit"),
            tick_time=tick_time,
            start_time=start_time,
            end_time=end_time,
        )
        if kind is None:
            continue
        phases[code] = phase
        event_type = EVENT_FIRST_BREAK if kind == "break" else EVENT_FIRST_TOUCH
        events.append(
            _record_from_tick(
                trade_date=trade_date,
                event_type=event_type,
                tick=tick,
                names=names,
            )
        )
    return events, total, in_window


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", required=True, help="交易日 YYYYMMDD")
    parser.add_argument("--db", default=DEFAULT_DB, help="immutable DB")
    parser.add_argument("--db-root", default=DEFAULT_DB_ROOT, help="MDBX 数据根目录")
    parser.add_argument("--bin", default=DEFAULT_BIN, help="qsg-signal-live 路径")
    parser.add_argument("--signal", default=DEFAULT_SIGNAL, help="重放用的单个因子 .so")
    parser.add_argument(
        "--tick-jsonl",
        default="",
        help="已导出的 tick JSONL；给了就不重放 MDBX",
    )
    parser.add_argument("--start-time", default=os.getenv("QSG_SCORE_AUDIT_START_TIME", "09:30:00"))
    parser.add_argument("--end-time", default=os.getenv("QSG_SCORE_AUDIT_END_TIME", "14:57:00"))
    parser.add_argument("--dry-run", action="store_true", help="只打印，不写库")
    args = parser.parse_args()

    if not Path(args.db).is_file():
        print(f"DB 不存在：{args.db}", file=sys.stderr)
        return 2

    names = _load_names(args.db)

    if args.tick_jsonl:
        lines: Iterable[str] = _iter_tick_lines_from_file(args.tick_jsonl)
        seg = None
    else:
        seg = f"/dev/shm/qsg_audit_scan_{os.getpid()}"
        lines = _iter_tick_lines_from_host(
            bin_path=args.bin,
            db_root=args.db_root,
            trade_date=args.date,
            signal=args.signal,
            segment=seg,
        )

    try:
        events, total, in_window = scan(
            lines=lines,
            trade_date=args.date,
            start_time=args.start_time,
            end_time=args.end_time,
            names=names,
        )
    finally:
        if seg:
            Path(seg).unlink(missing_ok=True)

    touches = [e for e in events if e["event_type"] == EVENT_FIRST_TOUCH]
    breaks = [e for e in events if e["event_type"] == EVENT_FIRST_BREAK]
    print(
        f"[scan] ticks={total} 窗口内={in_window} "
        f"first_touch={len(touches)} first_break={len(breaks)}"
    )

    written = 0
    for record in events:
        if args.dry_run:
            continue
        if write_limit_up_log(args.db, record):
            written += 1

    if args.dry_run:
        for record in sorted(events, key=lambda r: (r["tick_time"], r["ts_code"])):
            print(
                f"  {record['tick_time']} {record['ts_code']} {record['event_type']:<12} "
                f"price={record['price']} ul={record['upper_limit']} "
                f"pct={record['pct_chg']} name={record['name']}"
            )
        print("[scan] dry-run，未写库")
    else:
        print(f"[scan] 已写入 {written} 行（已存在的按 PK 保留第一条，不覆盖）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
