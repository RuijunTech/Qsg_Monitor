#!/usr/bin/env python3
"""行情延迟探针：连 quote_server 的 JSON 流（默认 127.0.0.1:51567），采样 N 秒。

延迟口径：**收到该行的本地墙钟时间 - 行内交易所时间**（tick.time）。
- ``延迟``：该条记录被探针读到时的端到端延迟（含 quote_server 内部排队）。
- ``最新``：采样窗口内看到的最大交易所时间；``收到时延迟`` 是它的真实延迟，
  不受探针解析速度影响（按 chunk 记录读到的墙钟）。
- tick/index 是**批量到达**的（可能整个 10s 窗口一条都没有），单次短采样的
  ``age`` 会偏大，判断"当前延迟"应看 ``收到时延迟``。

用法：
  python3 tools/quote_latency_probe.py                 # 10s
  python3 tools/quote_latency_probe.py -s 30 --per-second
  python3 tools/quote_latency_probe.py --port 51567

注意：order 行里有两个 "type" 键，必须取第一个（字符串类型），
见 docs/dev-data-guide.md。
"""

from __future__ import annotations

import argparse
import collections
import datetime
import re
import socket
import time

TYPE_RE = re.compile(rb'"type":"(tick|order|index)"')
CATS = ("tick", "order", "index")


def now_sec() -> float:
    n = datetime.datetime.now()
    return n.hour * 3600 + n.minute * 60 + n.second + n.microsecond / 1e6


def fmt_sec(v: float) -> str:
    h, rem = divmod(v, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02d}:{int(m):02d}:{s:06.3f}"


def pct(v: list[float], p: float) -> float:
    v = sorted(v)
    return v[min(len(v) - 1, int(len(v) * p / 100))]


def parse_chunk(chunk: bytes) -> list[tuple[str, float]]:
    """返回 [(类别, 交易所秒)]；纯 C 级查找，避免逐行正则拖慢读取。"""
    out: list[tuple[str, float]] = []
    pos = 0
    while True:
        m = TYPE_RE.search(chunk, pos)
        if not m:
            return out
        p = chunk.find(b'"time":"', m.end(), m.end() + 400)
        if p < 0:
            pos = m.end()
            continue
        t = p + 8  # 'HH:MM:SS.mmm'
        try:
            et = (
                int(chunk[t:t + 2]) * 3600
                + int(chunk[t + 3:t + 5]) * 60
                + int(chunk[t + 6:t + 8])
                + int(chunk[t + 9:t + 12]) / 1000.0
            )
        except ValueError:
            pos = m.end()
            continue
        out.append((m.group(1).decode(), et))
        pos = m.end()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=51567)
    ap.add_argument("-s", "--seconds", type=float, default=10.0)
    ap.add_argument("--per-second", action="store_true", help="打印每秒每类条数")
    args = ap.parse_args()

    s = socket.create_connection((args.host, args.port), timeout=5)
    s.setblocking(False)
    t0 = time.time()
    cnt: collections.Counter = collections.Counter()
    lat: dict[str, list[float]] = collections.defaultdict(list)
    newest: dict[str, tuple[float, float]] = {}  # cat -> (交易所秒, 收到墙钟秒)
    per_sec: dict[int, collections.Counter] = collections.defaultdict(collections.Counter)
    buf = b""  # 半行残留（chunk 可能截断行）

    while time.time() - t0 < args.seconds:
        try:
            data = s.recv(1 << 22)
            if not data:
                print("socket closed by peer")
                break
            wall = now_sec()
            buf += data
            # 只处理完整行，避免把被截断的行算错
            cut = buf.rfind(b"\n")
            if cut < 0:
                continue
            chunk, buf = buf[:cut], buf[cut + 1:]
            sec = int(time.time() - t0)
            for cat, et in parse_chunk(chunk):
                cnt[cat] += 1
                per_sec[sec][cat] += 1
                lat[cat].append(wall - et)
                if cat not in newest or et > newest[cat][0]:
                    newest[cat] = (et, wall)
        except BlockingIOError:
            time.sleep(0.005)
    s.close()
    end = now_sec()

    print(f"采样 {args.seconds:g}s，共 {sum(cnt.values())} 行（{args.host}:{args.port}）")
    for cat in CATS:
        v = lat.get(cat)
        if not v:
            print(f"  {cat:<5}: 0 条（该类按批到达，窗口内无数据）")
            continue
        et, wall = newest[cat]
        print(
            f"  {cat:<5}: {len(v):>8} 条 | 最新 {fmt_sec(et)}"
            f" | 收到时延迟 {wall - et:6.1f}s | 结束时 age {end - et:6.1f}s"
            f" | p50={pct(v, 50):6.1f}s p90={pct(v, 90):6.1f}s max={max(v):6.1f}s"
        )
    if args.per_second:
        print("每秒条数:")
        for sec in sorted(per_sec):
            parts = [f"{cat}={per_sec[sec].get(cat, 0)}" for cat in CATS]
            print(f"  {sec:>3}s: " + "  ".join(parts))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
