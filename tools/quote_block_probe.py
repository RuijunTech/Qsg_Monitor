#!/usr/bin/env python3
"""quote_server 行情阻塞探针：逐秒采样并落盘，事后可分析。

采样对象（都不需要 root）：
  ① 51522 上游连接：ss -tin 的 bytes_received / Retr / rcv_ooopack / rtt
  ② quote_server 线程 CPU：/proc/<pid>/task/*/stat
  ③ quote_server 落库水位：/srv/quote/logs/quote_server_data_<date>.log 的 stored/last_exch
  ④ 磁盘：/proc/diskstats（写字节、util、await）
  ⑤ JSON 客户端数：/proc/net/tcp(|6) 本地端口 51567 的 ESTABLISHED 数
  ⑥ quote_server 主日志计数器：db open fail / writer not ready / slow consumer / 解析失败

不做的事：不连 51567（避免给写库线程增加 JSON 序列化成本）。

用法：
  # 记录（默认 1s 一条 JSONL，落 logs/quote-block/quote-block-YYYYMMDD.jsonl）
  python3 tools/quote_block_probe.py
  python3 tools/quote_block_probe.py -i 1 -o /tmp/qb.jsonl
  python3 tools/quote_block_probe.py --duration 1800
  python3 tools/quote_block_probe.py --until 10:30   # 10:30 自动停，停时落 summary

  # 事后分析（输出每分钟汇总 + 判定，可写 CSV）
  python3 tools/quote_block_probe.py --report logs/quote-block/quote-block-20261208.jsonl
  python3 tools/quote_block_probe.py --report qb.jsonl --csv /tmp/qb-summary.csv

判据（report 里会自动算）：
  到达率估计 = wire_bps / B0      （B0 = 每落库一条在线路上的平均字节数）
  比值 = 到达率估计 / 落库率
    比值 ≈ 1      → 上游/链路慢（数据本来就没到那么快）
    比值 ≥ 1.5    → 本地慢（数据到了但存不下去；再结合 hot_cpu/disk_util 分 CPU/磁盘）
    滞后 < 3s     → 已追平
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import os
import re
import signal
import statistics
import subprocess
import sys
import time
from datetime import datetime

# ---------------------------------------------------------------- 常量

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_OUT_DIR = os.path.join(REPO_ROOT, "logs", "quote-block")
QUOTE_BIN = "/srv/quote/quote_server"
QUOTE_LOG_DIR = "/srv/quote/logs"

PORT_UPSTREAM = 51522
PORT_JSON = 51567
PORT_UPSTREAM_HEX = f"{PORT_UPSTREAM:04X}"
PORT_JSON_HEX = f"{PORT_JSON:04X}"

CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100

RE_BYTES = re.compile(r"bytes_received:(\d+)")
RE_RETRANS = re.compile(r"retrans:(\d+)/(\d+)")
RE_OOO = re.compile(r"rcv_ooopack:(\d+)")
RE_RTT = re.compile(r"\brtt:([0-9.]+)")
RE_DELIVERY = re.compile(r"delivery_rate:(\d+)")
RE_STORED = re.compile(r"stored=(\d+) last_exch=([0-9:.]+)")

LOG_COUNTERS = {
    "db_open_fail": "db_writer open failed",
    "writer_not_ready": "writer not ready, drop rec",
    "slow_consumer": "json sink slow consumer, drop",
    "bad_rec": "bad rec len",
    "parse_fail": "batch parse failed",
}

VERDICT_OK = "OK"
VERDICT_UPSTREAM = "UPSTREAM"
VERDICT_LOCAL = "LOCAL"
VERDICT_UNKNOWN = "UNCERTAIN"


# ---------------------------------------------------------------- 基础工具

def now_local() -> datetime:
    return datetime.now()


def date_tag(dt: datetime | None = None) -> str:
    return (dt or now_local()).strftime("%Y%m%d")


def read_text(path: str) -> str | None:
    try:
        with open(path, "r", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def find_quote_pid() -> int | None:
    """按 cmdline 精确匹配 /srv/quote/quote_server，避免 pgrep 自匹配。"""
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        raw = read_text(f"/proc/{entry}/cmdline")
        if not raw:
            continue
        argv0 = raw.split("\0", 1)[0]
        if argv0 == QUOTE_BIN:
            return int(entry)
    return None


def read_cmdline(pid: int) -> str:
    raw = read_text(f"/proc/{pid}/cmdline") or ""
    return " ".join(x for x in raw.split("\0") if x)


def parse_sod(hms: str) -> float:
    """'HH:MM:SS.mmm' → 当日秒。"""
    h, m, s = hms.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def wall_sod(dt: datetime) -> float:
    return dt.hour * 3600 + dt.minute * 60 + dt.second + dt.microsecond / 1e6


# ---------------------------------------------------------------- 采样器

class LogTail:
    """增量 tail：只读新增内容；文件被截断/轮转时自动重来。"""

    def __init__(self, path_fn):
        self.path_fn = path_fn
        self.path: str | None = None
        self.offset = 0
        self.counters = {k: 0 for k in LOG_COUNTERS}
        self.last_stored: int | None = None
        self.last_exch: str | None = None
        self.last_line_ts: str | None = None
        # 读到该状态行的本地墙钟（用于算滞后，避免两次状态行之间滞后虚增）
        self.last_line_wall: float | None = None

    def poll(self) -> None:
        path = self.path_fn()
        if path != self.path:
            self.path = path
            self.offset = 0
        try:
            size = os.path.getsize(path)
        except OSError:
            return
        if size < self.offset:
            self.offset = 0
        if size == self.offset:
            return
        try:
            with open(path, "r", errors="replace") as f:
                f.seek(self.offset)
                chunk = f.read()
                self.offset = f.tell()
        except OSError:
            return

        for line in chunk.splitlines():
            for key, needle in LOG_COUNTERS.items():
                if needle in line:
                    self.counters[key] += 1
            m = RE_STORED.search(line)
            if m:
                self.last_stored = int(m.group(1))
                self.last_exch = m.group(2)
                self.last_line_wall = time.time()
                self.last_line_ts = line[1:20] if line.startswith("[") else None


class ThreadCpu:
    """按 tid 记录进程累计 CPU ticks；处理线程生灭。"""

    def __init__(self):
        self.prev: dict[int, int] = {}
        self.comm: dict[int, str] = {}

    def poll(self, pid: int) -> tuple[dict[int, int], dict[int, int], int | None, int]:
        cur: dict[int, int] = {}
        delta: dict[int, int] = {}
        try:
            tids = os.listdir(f"/proc/{pid}/task")
        except OSError:
            return {}, {}, None, 0
        for tid_s in tids:
            if not tid_s.isdigit():
                continue
            tid = int(tid_s)
            raw = read_text(f"/proc/{pid}/task/{tid}/stat")
            if not raw:
                continue
            try:
                rest = raw.split(") ", 1)[1].split()
                ticks = int(rest[11]) + int(rest[12])  # utime + stime
            except (IndexError, ValueError):
                continue
            cur[tid] = ticks
            prev = self.prev.get(tid)
            if prev is not None:
                delta[tid] = max(0, ticks - prev)
            if tid not in self.comm:
                self.comm[tid] = (read_text(f"/proc/{pid}/task/{tid}/comm") or "").strip()
        self.prev = cur
        hot_tid = max(delta, key=delta.get) if delta else None
        hot = delta.get(hot_tid, 0) if hot_tid is not None else 0
        if hot <= 0:
            hot_tid = None
        return cur, delta, hot_tid, hot


class DiskStat:
    """读 /proc/diskstats，算写吞吐/util/await。"""

    # 0-based after split: 0 major,1 minor,2 name,3 reads,4 merged,5 sec_read,
    # 6 ms_read,7 writes,8 merged_w,9 sec_written,10 ms_write,11 io_in_progress,
    # 12 io_ms,13 weighted_ms
    IDX_WRITES = 7
    IDX_SEC_W = 9
    IDX_IO_MS = 12
    IDX_WEIGHT = 13

    def __init__(self, dev: str):
        self.dev = dev
        self.prev: tuple[int, int, int, int] | None = None

    def poll(self, dt: float) -> dict:
        raw = read_text("/proc/diskstats") or ""
        fields = None
        for line in raw.splitlines():
            parts = line.split()
            if len(parts) >= 14 and parts[2] == self.dev:
                fields = parts
                break
        if fields is None:
            return {"dev": self.dev, "available": False}
        cur = (
            int(fields[self.IDX_WRITES]),
            int(fields[self.IDX_SEC_W]),
            int(fields[self.IDX_IO_MS]),
            int(fields[self.IDX_WEIGHT]),
        )
        out = {"dev": self.dev, "available": True}
        if self.prev is not None:
            dw = max(0, cur[0] - self.prev[0])
            dsec = max(0, cur[1] - self.prev[1])
            dio = max(0, cur[2] - self.prev[2])
            dweight = max(0, cur[3] - self.prev[3])
            out.update(
                writes_delta=dw,
                w_bytes_delta=dsec * 512,
                w_bps=round(dsec * 512 / dt, 1) if dt > 0 else 0.0,
                util_pct=round(min(100.0, dio / dt / 10.0), 1) if dt > 0 else 0.0,
                await_ms=round(dweight / dw, 2) if dw > 0 else 0.0,
            )
        self.prev = cur
        return out


def find_disk_for(path: str) -> str:
    try:
        out = subprocess.run(
            ["findmnt", "-n", "-o", "SOURCE", "-T", path],
            capture_output=True, text=True, timeout=2,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out = ""
    if out.startswith("/dev/"):
        return os.path.basename(out)
    return "nvme0n1"


def sample_upstream() -> tuple[int, list[dict]]:
    """返回 (连接数, 每个连接的 {key, bytes, recv_q, retrans, ooo, rtt_ms, delivery_bps})。"""
    try:
        raw = subprocess.run(
            ["ss", "-H", "-tin", "state", "established", f"( sport = :{PORT_UPSTREAM} )"],
            capture_output=True, text=True, timeout=3,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return 0, []

    conns: list[dict] = []
    pending = None
    for line in raw.splitlines():
        if not line:
            continue
        if line[0] not in (" ", "\t"):
            parts = line.split()
            if len(parts) < 4:
                pending = None
                continue
            pending = {
                "recv_q": int(parts[0]) if parts[0].isdigit() else 0,
                "local": parts[2],
                "peer": parts[3],
                "key": f"{parts[2]}->{parts[3]}",
            }
            conns.append(pending)
        else:
            if pending is None:
                continue
            m = RE_BYTES.search(line)
            if m:
                pending["bytes"] = int(m.group(1))
            # 这些字段在 ss 里“无事件时不打印”，按 0 处理更利于事后分析
            m = RE_RETRANS.search(line)
            pending["retrans"] = int(m.group(1)) if m else 0
            pending["retrans_total"] = int(m.group(2)) if m else 0
            m = RE_OOO.search(line)
            pending["ooo"] = int(m.group(1)) if m else 0
            m = RE_RTT.search(line)
            if m:
                pending["rtt_ms"] = float(m.group(1))
            m = RE_DELIVERY.search(line)
            if m:
                pending["delivery_bps"] = int(m.group(1))
    # 兼容没有 detail 行的情况
    conns = [c for c in conns if "bytes" in c]
    return len(conns), conns


def count_json_clients() -> int:
    n = 0
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        raw = read_text(path) or ""
        for line in raw.splitlines()[1:]:
            parts = line.split()
            if len(parts) < 4:
                continue
            local, st = parts[1], parts[3]
            if st != "01":
                continue
            if local.rsplit(":", 1)[-1].upper() == PORT_JSON_HEX:
                n += 1
    return n


# ---------------------------------------------------------------- record 模式

class Recorder:
    def __init__(self, out: str, interval: float, disk: str, until_epoch: float | None = None):
        self.out = out
        self.interval = interval
        self.until_epoch = until_epoch
        self.disk = DiskStat(disk)
        self.threads = ThreadCpu()
        self.data_log = LogTail(lambda: os.path.join(
            QUOTE_LOG_DIR, f"quote_server_data_{date_tag()}.log"))
        self.main_log = LogTail(lambda: os.path.join(
            QUOTE_LOG_DIR, f"quote_server_{date_tag()}.log"))
        self.prev_wire: dict[str, int] = {}
        self.wire_total = 0.0          # 自启动以来累计到达字节（跨重连）
        self.wire_points: collections.deque[tuple[float, float]] = collections.deque(maxlen=64)
        self.wire_window = 10.0
        self.prev_stored: int | None = None
        # stored 每 10s 才更新一次：只在“变化点”之间算速率，避免逐秒差值为 0 / 衰减
        self.store_points: collections.deque[tuple[float, int]] = collections.deque(maxlen=8)
        self.store_rate: float | None = None
        self._lag_wall: float | None = None
        self._lag_s: float | None = None
        self.prev_t: float | None = None
        self.pid: int | None = None
        self.stop = False

        os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
        self.f = open(out, "a", buffering=1)
        self._write_meta()

    def _write_meta(self) -> None:
        self.pid = find_quote_pid()
        meta = {
            "type": "meta",
            "tool": "quote_block_probe",
            "version": 1,
            "started_at": now_local().isoformat(timespec="milliseconds"),
            "host": os.uname().nodename,
            "interval_s": self.interval,
            "planned_stop_at": (datetime.fromtimestamp(self.until_epoch).isoformat(timespec="seconds")
                                if self.until_epoch else None),
            "disk_dev": self.disk.dev,
            "quote_pid": self.pid,
            "quote_cmdline": read_cmdline(self.pid) if self.pid else None,
            "ports": {"upstream": PORT_UPSTREAM, "json": PORT_JSON},
            "clk_tck": CLK_TCK,
        }
        self.f.write(json.dumps(meta, ensure_ascii=False) + "\n")

    def stop_handler(self, *_):
        self.stop = True

    def run(self, duration: float | None) -> int:
        signal.signal(signal.SIGINT, self.stop_handler)
        signal.signal(signal.SIGTERM, self.stop_handler)
        t_start = time.time()
        deadline = self.until_epoch
        if duration:
            d = t_start + duration
            deadline = d if deadline is None else min(deadline, d)
        if deadline:
            print(f"[quote-block] 计划停止：{datetime.fromtimestamp(deadline):%Y-%m-%d %H:%M:%S}",
                  file=sys.stderr)
        while not self.stop:
            t0 = time.time()
            if deadline is not None and t0 >= deadline:
                break
            try:
                rec = self.sample(t0)
            except Exception as exc:  # noqa: BLE001 - 采样器不能因单点异常退出
                rec = {"type": "sample", "error": repr(exc)}
            rec["type"] = "sample"
            self.f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if rec.get("error"):
                print(f"[quote-block] sample error: {rec['error']}", file=sys.stderr)
            sleep = self.interval - (time.time() - t0)
            while sleep > 0 and not self.stop:
                time.sleep(min(sleep, 0.2))
                sleep = self.interval - (time.time() - t0)
        self.f.write(json.dumps({
            "type": "meta",
            "stopped_at": now_local().isoformat(timespec="milliseconds"),
        }, ensure_ascii=False) + "\n")
        self.f.close()
        print(f"[quote-block] 原始数据已写入 {self.out}", file=sys.stderr)

        # 顺手落一份分钟级汇总，事后不用再跑一次
        try:
            samples = load_records(self.out)
            b0, b0_n, b0_lag = estimate_b0(samples)
            rows = summarize_by_minute(samples, b0, b0_confident=(b0_n >= 20))
            summary = self.out.rsplit(".", 1)[0] + ".summary.csv"
            write_summary_csv(rows, summary)
            print_report(rows, b0, b0_n, b0_lag)
        except Exception as exc:  # noqa: BLE001
            print(f"[quote-block] 汇总失败（原始数据仍在）：{exc!r}", file=sys.stderr)
        return 0

    def sample(self, t0: float) -> dict:
        dt = self.interval if self.prev_t is None else max(1e-6, t0 - self.prev_t)
        self.prev_t = t0
        dt_now = now_local()

        if self.pid is None or not os.path.isdir(f"/proc/{self.pid}"):
            self.pid = find_quote_pid()

        # ① 上游线路
        n_conns, conn_raw = sample_upstream()
        wire_delta = 0
        for c in conn_raw:
            prev = self.prev_wire.get(c["key"])
            if prev is not None:
                wire_delta += max(0, c["bytes"] - prev)
            self.prev_wire[c["key"]] = c["bytes"]
        # 清掉已消失的连接
        keys = {c["key"] for c in conn_raw}
        self.prev_wire = {k: v for k, v in self.prev_wire.items() if k in keys}
        primary = max(conn_raw, key=lambda c: c.get("bytes", 0)) if conn_raw else {}
        wire_bps = wire_delta / dt
        self.wire_total += wire_delta
        self.wire_points.append((t0, self.wire_total))
        while len(self.wire_points) >= 2 and (t0 - self.wire_points[1][0]) >= self.wire_window:
            self.wire_points.popleft()
        wt0, wb0 = self.wire_points[0]
        wire_bps_10s = ((self.wire_total - wb0) / (t0 - wt0)) if (t0 - wt0) >= 5.0 else None

        # ② 线程 CPU
        if self.pid:
            thread_ticks, thread_delta, hot_tid, hot_ticks = self.threads.poll(self.pid)
        else:
            thread_ticks, thread_delta, hot_tid, hot_ticks = {}, {}, None, 0

        # ③ 落库水位
        self.data_log.poll()
        self.main_log.poll()
        stored = self.data_log.last_stored
        stored_delta = None
        if stored is None:
            store_rate = self.store_rate
        else:
            changed = self.prev_stored is not None and stored > self.prev_stored
            if stored != self.prev_stored:
                self.store_points.append((t0, stored))
            if changed:
                stored_delta = stored - self.prev_stored
            self.prev_stored = stored
            pts = self.store_points
            if len(pts) >= 2:
                dtp = pts[-1][0] - pts[-2][0]
                if dtp > 0:
                    self.store_rate = max(0.0, (pts[-1][1] - pts[-2][1]) / dtp)
            store_rate = self.store_rate

        # 滞后只在新状态行时更新；两次状态行之间 last_exch 不变，
        # 若每秒用当前墙钟重算，滞后会虚增到 ~11s 再跳回 0。
        if (self.data_log.last_exch and self.data_log.last_line_wall is not None
                and self.data_log.last_line_wall != self._lag_wall):
            self._lag_wall = self.data_log.last_line_wall
            lt = datetime.fromtimestamp(self.data_log.last_line_wall)
            lag = wall_sod(lt) - parse_sod(self.data_log.last_exch)
            if lag < -600:        # 跨日/时钟差兜底
                lag += 86400
            self._lag_s = round(lag, 3)
        lag_s = self._lag_s

        # ④ 磁盘
        disk = self.disk.poll(dt)

        # ⑤ JSON 客户端
        json_clients = count_json_clients()

        rec = {
            "ts": dt_now.isoformat(timespec="milliseconds"),
            "epoch": round(t0, 3),
            "pid": self.pid,
            # 上游
            "upstream_conns": n_conns,
            "wire_bytes_cum": primary.get("bytes"),
            "wire_bytes_delta": wire_delta,
            "wire_bytes_total": round(self.wire_total, 1),
            "wire_bps": round(wire_bps, 1),
            "wire_bps_10s": round(wire_bps_10s, 1) if wire_bps_10s is not None else None,
            "wire_rx_queue": primary.get("recv_q"),
            "wire_retrans": primary.get("retrans"),
            "wire_retrans_total": primary.get("retrans_total"),
            "wire_ooo": primary.get("ooo"),
            "wire_rtt_ms": primary.get("rtt_ms"),
            "wire_delivery_bps": primary.get("delivery_bps"),
            # 落库
            "stored": stored,
            "stored_delta": stored_delta,
            "store_rate": round(store_rate, 1) if store_rate is not None else None,
            "last_exch": self.data_log.last_exch,
            "lag_s": lag_s,
            "lag_line_age_s": (round(time.time() - self.data_log.last_line_wall, 1)
                               if self.data_log.last_line_wall else None),
            # CPU
            "proc_cpu_ticks": sum(thread_ticks.values()) if thread_ticks else None,
            "hot_tid": hot_tid,
            "hot_cpu_ticks": hot_ticks,
            "hot_cpu_pct": round(hot_ticks / CLK_TCK / dt * 100, 1) if dt > 0 else None,
            "threads_total": len(thread_ticks),
            "thread_cpu_ticks": thread_ticks,
            "thread_cpu_delta": thread_delta,
            # 磁盘
            "disk": disk,
            # JSON
            "json_clients": json_clients,
            # 日志计数器（累计）
            "log_counters": dict(self.main_log.counters),
        }
        return rec


# ---------------------------------------------------------------- report 模式

def load_records(path: str) -> list[dict]:
    out = []
    with open(path, "r", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") == "sample" and not obj.get("error"):
                out.append(obj)
    return out


def estimate_b0(samples: list[dict]) -> tuple[float | None, int, float | None]:
    """用“滞后最小的一批样本”估 B0 = wire_bps / store_rate。"""
    base = [s for s in samples
            if (s.get("wire_bps_10s") or s.get("wire_bps"))
            and s.get("store_rate") and s.get("lag_s") is not None]
    # 优先用连续竞价（速率高）的样本，避免拿竞价时段的记录构成当基准
    cand = ([s for s in base if s["store_rate"] > 10000]
            or [s for s in base if s["store_rate"] > 2000]
            or [s for s in base if s["store_rate"] > 200])
    if not cand:
        return None, 0, None
    cand.sort(key=lambda s: s["lag_s"])
    n = max(3, len(cand) // 5)
    window = cand[:n]
    ratios = [(s.get("wire_bps_10s") or s["wire_bps"]) / s["store_rate"] for s in window]
    b0 = statistics.median(ratios)
    lags = [s["lag_s"] for s in window]
    return b0, len(window), max(lags)


def summarize_by_minute(samples: list[dict], b0: float | None, b0_confident: bool = True) -> list[dict]:
    buckets: dict[str, list[dict]] = {}
    for s in samples:
        ts = s.get("ts", "")
        minute = ts[:16]  # YYYY-MM-DDTHH:MM
        buckets.setdefault(minute, []).append(s)

    rows = []
    for minute in sorted(buckets):
        group = buckets[minute]
        n = len(group)

        def med(key):
            vals = [s.get(key) for s in group if s.get(key) is not None]
            return statistics.median(vals) if vals else None

        wire_bps = med("wire_bps_10s") or med("wire_bps")
        # 分钟级落库率：用组内首尾 stored 算，避免 10s 状态行量化带来的锯齿
        store_rate = None
        if len(group) >= 2:
            first, last = group[0], group[-1]
            if (first.get("stored") is not None and last.get("stored") is not None
                    and last["epoch"] > first["epoch"]):
                store_rate = (last["stored"] - first["stored"]) / (last["epoch"] - first["epoch"])
        if store_rate is None:
            store_rate = med("store_rate")
        lag_vals = [s.get("lag_s") for s in group if s.get("lag_s") is not None]
        lag = statistics.median(lag_vals) if lag_vals else None
        slope = None
        if len(lag_vals) >= 2:
            slope = round((lag_vals[-1] - lag_vals[0]) / max(1e-6, (n - 1) / 60.0), 2)

        hot_pct = med("hot_cpu_pct")
        disk_util = None
        disk_w_bps = None
        du = [s["disk"].get("util_pct") for s in group if s.get("disk", {}).get("util_pct") is not None]
        dw = [s["disk"].get("w_bps") for s in group if s.get("disk", {}).get("w_bps") is not None]
        if du:
            disk_util = statistics.median(du)
        if dw:
            disk_w_bps = statistics.median(dw)

        arrival = wire_bps / b0 if (b0 and wire_bps is not None) else None
        ratio = arrival / store_rate if (arrival is not None and store_rate) else None

        verdict = VERDICT_UNKNOWN
        if lag is not None and lag < 3:
            verdict = VERDICT_OK
        elif ratio is not None and n >= 20 and b0_confident:
            if ratio >= 1.5:
                verdict = VERDICT_LOCAL
            elif ratio <= 1.25:
                verdict = VERDICT_UPSTREAM

        rows.append({
            "minute": minute,
            "samples": n,
            "wire_bps": round(wire_bps, 0) if wire_bps is not None else None,
            "arrival_est": round(arrival, 0) if arrival is not None else None,
            "store_rate": round(store_rate, 0) if store_rate is not None else None,
            "ratio": round(ratio, 2) if ratio is not None else None,
            "lag_s": round(lag, 1) if lag is not None else None,
            "lag_slope": slope,
            "hot_cpu_pct": round(hot_pct, 1) if hot_pct is not None else None,
            "disk_util_pct": disk_util,
            "disk_w_bps": disk_w_bps,
            "json_clients": med("json_clients"),
            "upstream_conns": med("upstream_conns"),
            "verdict": verdict,
        })
    return rows


def print_report(rows: list[dict], b0: float | None, b0_n: int, b0_lag: float | None) -> None:
    if not rows:
        print("没有可分析的样本。")
        return
    if b0:
        conf = "高" if b0_n >= 20 else "低（样本少，建议用 --b0 指定）"
        print(f"B0 = {b0:.1f} bytes/record（用 {b0_n} 个低滞后样本估计，最大滞后 {b0_lag}s；置信度 {conf}）")
    else:
        print("B0 无法估计（没有追平样本），请用 --b0 指定")
    print()
    header = ("minute            wire_B/s  到达/s  落库/s  ratio  lag(s) slope  hotCPU% disk%  "
              "wMB/s JSON  conns verdict")
    print(header)
    print("-" * len(header))
    for r in rows:
        def fmt(v, w, d=0):
            if v is None:
                return " " * (w - 1) + "-"
            return f"{v:>{w}.{d}f}" if isinstance(v, float) else f"{v:>{w}}"
        print(
            f"{r['minute']}  "
            f"{fmt(r['wire_bps'], 9)} {fmt(r['arrival_est'], 7)} {fmt(r['store_rate'], 7)} "
            f"{fmt(r['ratio'], 5, 2)} {fmt(r['lag_s'], 6, 1)} {fmt(r['lag_slope'], 6, 1)} "
            f"{fmt(r['hot_cpu_pct'], 7, 1)} {fmt(r['disk_util_pct'], 5, 1)} "
            f"{(r['disk_w_bps'] or 0)/1e6:5.1f} {fmt(r['json_clients'], 4)} "
            f"{fmt(r['upstream_conns'], 5)}  {r['verdict']}"
        )
    print()
    counts = {}
    for r in rows:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    print("判定统计：" + "  ".join(f"{k}={v}分钟" for k, v in sorted(counts.items())))
    print("说明：UPSTREAM=上游/链路慢；LOCAL=本地慢（结合 hotCPU/disk 再分 CPU/磁盘）；"
          "OK=已追平；UNCERTAIN=证据不足。ratio 是 到达/落库，≥1.5 才算本地慢。")


def write_summary_csv(rows: list[dict], path: str) -> None:
    if not rows:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    print(f"汇总 CSV: {path}")


# ---------------------------------------------------------------- CLI

def main() -> int:
    ap = argparse.ArgumentParser(
        description="quote_server 阻塞探针：采样落盘 + 事后分析",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )
    ap.add_argument("-i", "--interval", type=float, default=1.0, help="采样间隔秒（默认 1）")
    ap.add_argument("-o", "--out", default=None,
                    help="输出 JSONL（默认 logs/quote-block/quote-block-YYYYMMDD.jsonl）")
    ap.add_argument("--duration", type=float, default=None, help="运行时长秒（默认直到 Ctrl+C）")
    ap.add_argument("--until", default=None, metavar="HH:MM[:SS]",
                    help="按墙钟时间自动停止（例：--until 10:30）")
    ap.add_argument("--disk", default=None, help="磁盘设备名（默认按 /srv/quote 所在的挂载点推断）")
    ap.add_argument("--report", metavar="JSONL", default=None, help="分析已有 JSONL 并打印每分钟汇总")
    ap.add_argument("--csv", default=None, help="配合 --report：把汇总写成 CSV")
    ap.add_argument("--b0", type=float, default=None, help="手工指定 B0（bytes/record），跳过自动估计")
    args = ap.parse_args()

    if args.report:
        samples = load_records(args.report)
        if args.b0:
            b0, b0_n, b0_lag = args.b0, 0, None
        else:
            b0, b0_n, b0_lag = estimate_b0(samples)
            if b0_lag is not None and b0_lag > 60:
                print(f"[warn] B0 估计所用样本的最小滞后仍有 {b0_lag}s，建议收盘后用一个\n"
                      f"       追平窗口重新校准，并用 --b0 指定。", file=sys.stderr)
        rows = summarize_by_minute(samples, b0, b0_confident=(b0_n >= 20))
        print_report(rows, b0, b0_n, b0_lag)
        if args.csv:
            write_summary_csv(rows, args.csv)
        return 0

    out = args.out or os.path.join(
        DEFAULT_OUT_DIR, f"quote-block-{date_tag()}.jsonl")
    disk = args.disk or find_disk_for("/srv/quote")

    until_epoch = None
    if args.until:
        fmt = "%H:%M:%S" if args.until.count(":") == 2 else "%H:%M"
        try:
            target = datetime.strptime(args.until, fmt)
        except ValueError:
            ap.error(f"--until 格式应为 HH:MM 或 HH:MM:SS，收到 {args.until!r}")
        now = now_local()
        until_dt = now.replace(hour=target.hour, minute=target.minute,
                               second=target.second, microsecond=0)
        if until_dt <= now:
            ap.error(f"--until {args.until} 已过去（当前 {now:%H:%M:%S}）")
        until_epoch = until_dt.timestamp()

    rec = Recorder(out, args.interval, disk, until_epoch=until_epoch)
    return rec.run(args.duration)


if __name__ == "__main__":
    raise SystemExit(main())
