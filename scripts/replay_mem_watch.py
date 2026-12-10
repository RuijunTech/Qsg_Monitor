#!/usr/bin/env python3
"""回放内存看门狗：采样 host/app 内存 + 回放进度，超阈值自动停并做收尾。

用法: replay_mem_watch.py <max_seconds>
收尾（无论正常结束还是阈值触发）：停链路 → 从最新备份还原 20261208 快照表
→ 清 /dev/shm → 按 dev 方式重启后端 + Runner（live）。
"""
import glob
import os
import re
import signal
import sqlite3
import subprocess
import sys
import time

REPO = "/home/liuhong/qbuild/Qsg_Monitor"
SVC = f"{REPO}/service"
BLOG = f"{REPO}/logs/backend-dev.log"
CSV = f"{REPO}/logs/replay-mem-20261208.csv"
DATE = "20261208"

FREE_STOP_MB = 600.0        # 机器可用内存低于此值就停
HOST_RSS_STOP_MB = 11000.0  # 宿主 RSS 上限
MAX_S = float(sys.argv[1]) if len(sys.argv) > 1 else 5400.0
SAMPLE_S = 20.0

pat_prog = re.compile(r"tick_hwm=(\d\d):(\d\d):(\d\d)")


def pids_matching(*subs):
    out = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            cmd = open(f"/proc/{d}/cmdline", "rb").read().decode("utf8", "ignore").replace("\0", " ")
        except OSError:
            continue
        if any(s in cmd for s in subs):
            out.append(int(d))
    return out


def port_pids(port=7001):
    out = subprocess.run(["ss", "-tlnp"], capture_output=True, text=True).stdout
    pids = set()
    for line in out.splitlines():
        if f":{port} " in line:
            pids |= {int(x) for x in re.findall(r"pid=(\d+)", line)}
    return pids


def status(pid, key):
    try:
        for line in open(f"/proc/{pid}/status"):
            if line.startswith(key + ":"):
                return int(line.split()[1]) / 1024.0
    except OSError:
        pass
    return 0.0


def meminfo():
    out = {}
    for line in open("/proc/meminfo"):
        k, _, v = line.partition(":")
        out[k] = int(v.split()[0]) / 1024.0
    return out


def tick_hwm():
    try:
        with open(BLOG, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - 300_000))
            data = fh.read().decode("utf8", "ignore")
    except OSError:
        return None
    found = pat_prog.findall(data)
    if not found:
        return None
    h, mi, s = map(int, found[-1])
    return h * 3600 + mi * 60 + s


def hm(sec):
    return "%d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60) if sec else "-"


def kill_all():
    targets = set()
    targets |= set(pids_matching("replay-to.sh"))
    targets |= set(pids_matching("qsg-signal-live --db-root"))
    targets |= set(pids_matching("app.runner.multi_main"))
    targets |= set(pids_matching("uvicorn app.main:app"))
    targets |= port_pids(7001)
    me = os.getpid()
    killed = []
    for pid in targets:
        if pid == me:
            continue
        try:
            os.kill(pid, signal.SIGKILL)
            killed.append(pid)
        except ProcessLookupError:
            pass
    time.sleep(3)
    # 宿主可能被 supervisor 拉起，再扫一遍
    for pid in set(pids_matching("qsg-signal-live --db-root")) | port_pids(7001):
        if pid != me:
            try:
                os.kill(pid, signal.SIGKILL)
                killed.append(pid)
            except ProcessLookupError:
                pass
    time.sleep(2)
    return killed


def restore():
    baks = sorted(glob.glob(f"{SVC}/data/backups/snapshot-{DATE}-*.db"))
    if not baks:
        return "-", 0
    bak = baks[-1]
    c = sqlite3.connect(f"{SVC}/data/immutablev2.db", timeout=30)
    c.execute("ATTACH DATABASE ? AS b", (bak,))
    tabs = [r[0] for r in c.execute("select name from b.sqlite_master where type='table'")]
    n = 0
    for t in tabs:
        if t.startswith("_"):
            continue
        n += c.execute(f"select count(*) from b.{t}").fetchone()[0]
        c.execute(f"delete from main.{t} where trade_date='{DATE}'")
        c.execute(f"insert into main.{t} select * from b.{t}")
    c.commit()
    c.execute("DETACH DATABASE b")
    c.close()
    return bak, n


def restart():
    subprocess.run(
        [
            "bash",
            "-lc",
            "cd %s && set -a && source .env.dev && set +a && export QSG_MODELS_ROOT=$PWD/models && "
            "setsid nohup .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 7001 "
            "--reload --reload-dir app >> ../logs/backend-dev.log 2>&1 < /dev/null & "
            "setsid nohup .venv/bin/python -m app.runner.multi_main >> ../logs/multi-runner.log 2>&1 < /dev/null &"
            % SVC
        ],
        check=False,
    )


def main():
    t0 = time.time()
    rows = []
    reason = "达到最大时长"
    with open(CSV, "w", buffering=1) as csv:
        csv.write("wall,replay,host_rss_mb,host_anon_mb,host_file_mb,app_anon_mb,runner_rss_mb,free_mb,shm_mb\n")
        print(f"{'墙钟':>8} {'回放':>8} {'hostRSS':>8} {'anon':>7} {'file':>8} {'appAnon':>8} {'runner':>7} {'free':>6} {'shm':>5}", flush=True)
        while time.time() - t0 < MAX_S:
            host = pids_matching("qsg-signal-live --db-root")
            app = sorted(port_pids(7001))
            runner = pids_matching("app.runner.multi_main")
            hpid = host[0] if host else 0
            apid = app[0] if app else 0
            rpid = runner[0] if runner else 0
            mi = meminfo()
            free = mi.get("MemAvailable", 0.0)
            shm = mi.get("Shmem", 0.0)
            t = tick_hwm()
            rss, anon, fil = status(hpid, "VmRSS"), status(hpid, "RssAnon"), status(hpid, "RssFile")
            aanon = status(apid, "RssAnon")
            rrss = status(rpid, "VmRSS")
            line = f"{time.strftime('%H:%M:%S'):>8} {hm(t):>8} {rss:>7.0f}M {anon:>6.0f}M {fil:>7.0f}M {aanon:>7.0f}M {rrss:>6.0f}M {free:>5.0f}M {shm:>4.0f}M"
            print(line, flush=True)
            csv.write(
                f"{time.strftime('%H:%M:%S')},{hm(t)},{rss:.0f},{anon:.0f},{fil:.0f},{aanon:.0f},{rrss:.0f},{free:.0f},{shm:.0f}\n"
            )
            rows.append((t, rss, anon, fil, aanon, free))
            if t and t >= 15 * 3600:
                reason = "回放到 15:00（全天）"
                break
            if free < FREE_STOP_MB:
                reason = f"可用内存 < {FREE_STOP_MB:.0f}MB"
                break
            if rss > HOST_RSS_STOP_MB:
                reason = f"宿主 RSS > {HOST_RSS_STOP_MB:.0f}MB"
                break
            time.sleep(SAMPLE_S)

    print("\n停止原因:", reason, flush=True)
    if rows:
        peak = max(rows, key=lambda r: r[1])
        print(
            "峰值: hostRSS=%.0fMB anon=%.0fMB file=%.0fMB appAnon=%.0fMB free=%.0fMB @回放=%s"
            % (peak[1], peak[2], peak[3], peak[4], peak[5], hm(peak[0])),
            flush=True,
        )
    killed = kill_all()
    print("已停进程:", killed, flush=True)
    bak, n = restore()
    print(f"快照表已从 {bak} 还原 {n} 行", flush=True)
    subprocess.run(["bash", f"{REPO}/scripts/cleanup-shm-segments.sh"], check=False)
    restart()
    print("已按 dev 方式重启后端 + Runner（live）", flush=True)


if __name__ == "__main__":
    main()
