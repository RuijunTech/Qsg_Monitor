#!/usr/bin/env python3
"""
import_event_stocks.py — 将 event-stocks-3d CSV 增量导入 SQLite。

功能：
  1. git pull 拉取最新数据（可选）
  2. 读取 02_event_stocks_recent_3d.csv
  3. 对事件做相似度聚类（Union-Find）：
       ≥ 0.80 → 合并，主版本取最早 calendar_day（同日取最小 main_id）
       0.65–0.80 → 独立保留，打 similar_group_id 标签
       < 0.65 → 独立事件，不处理
  4. 增量 upsert 进 SQLite（INSERT OR IGNORE，主键冲突则跳过）
  5. 打印导入摘要

用法：
  cd /home/huajun/ai_projects/Qsg_Monitor/service
  .venv/bin/python ../tools/import_event_stocks.py
  .venv/bin/python ../tools/import_event_stocks.py --no-pull   # 跳过 git pull
  .venv/bin/python ../tools/import_event_stocks.py --db /nas/event-stocks-cj/events.db
  .venv/bin/python ../tools/import_event_stocks.py --check     # 只检查更新，不导入

SQLite 路径默认：/nas/event-stocks-cj/events.db
数据源路径默认：/home/huajun/ai_projects/event-stocks-3d
"""

import argparse
import csv
import json
import sqlite3
import subprocess
import sys
from collections import defaultdict
from difflib import SequenceMatcher
from pathlib import Path

# ── 常量 ──────────────────────────────────────────────────────────────
REPO_DIR    = Path("/home/huajun/ai_projects/event-stocks-3d")
DEFAULT_DB  = Path("/nas/event-stocks-cj/events.db")
CSV_FILE    = "02_event_stocks_recent_3d.csv"
WATER_FILE  = "水位.json"

MERGE_THRESHOLD   = 0.80   # ≥ 此值：聚合
SIMILAR_THRESHOLD = 0.65   # ≥ 此值且 < MERGE_THRESHOLD：打标签不合并

#: 上游占位符：拿不到产业链层级时 layer 会写成 "** **" 之类的字面量。
NULL_LAYER_TOKENS = {"", "-", "--", "—", "－", "/", "null", "none", "n/a", "na"}


def normalize_layer(value: str | None) -> str | None:
    """把占位符 layer 归一化成 NULL（只由星号/空白组成的值视为占位符）。"""
    text = (value or "").strip()
    if not text or text.lower() in NULL_LAYER_TOKENS:
        return None
    if not text.strip("*＊ \t\r\n"):
        return None
    return text


def normalize_layer_column(con: sqlite3.Connection) -> int:
    """回填历史行：把占位符 layer 改成 NULL，返回更新行数。"""
    layers = con.execute(
        "SELECT DISTINCT layer FROM event_stocks WHERE layer IS NOT NULL"
    ).fetchall()
    updated = 0
    for (layer,) in layers:
        if normalize_layer(layer) is None:
            cur = con.execute(
                "UPDATE event_stocks SET layer = NULL WHERE layer = ?", (layer,)
            )
            updated += cur.rowcount
    return updated

# ── DDL ───────────────────────────────────────────────────────────────
DDL = """
CREATE TABLE IF NOT EXISTS event_stocks (
    -- 事件×股票唯一标识
    main_id         INTEGER NOT NULL,
    code            TEXT    NOT NULL,

    -- 事件字段
    calendar_day    TEXT    NOT NULL,   -- YYYY-MM-DD
    topic_name      TEXT,
    heat            INTEGER,
    if_chance       INTEGER,            -- 1=机会, 0=背景
    topic_update    TEXT,
    paipai_update   TEXT,
    event_page      TEXT,

    -- 股票字段
    name            TEXT,
    star_raw        TEXT,
    star_score      REAL,
    assoc_note      TEXT,
    direct_core     TEXT,               -- Y/N
    layer           TEXT,
    role_tag        TEXT,               -- 上游/中游/下游/配套
    industry1       TEXT,
    industry2       TEXT,
    market_value    TEXT,
    reason          TEXT,
    stock_calendar  TEXT,
    source_links    TEXT,

    -- 去重与相似度字段
    primary_main_id INTEGER NOT NULL,   -- 聚类主版本的 main_id（自身为主版本时 = main_id）
    is_followup     INTEGER NOT NULL DEFAULT 0,  -- 1=次版本新增股票（主版本无此股票）
    similar_group_id TEXT,              -- 疑似相关组 ID（格式："min_id-max_id"），NULL=无相似

    -- 导入元数据
    imported_at     TEXT NOT NULL,      -- 导入时间 ISO8601

    PRIMARY KEY (main_id, code)
);

CREATE INDEX IF NOT EXISTS idx_code            ON event_stocks(code);
CREATE INDEX IF NOT EXISTS idx_calendar_day    ON event_stocks(calendar_day);
CREATE INDEX IF NOT EXISTS idx_primary_main_id ON event_stocks(primary_main_id);
CREATE INDEX IF NOT EXISTS idx_if_chance       ON event_stocks(if_chance);
CREATE INDEX IF NOT EXISTS idx_topic_name      ON event_stocks(topic_name);

-- 水位记录表（每次导入记录）
CREATE TABLE IF NOT EXISTS import_log (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    imported_at     TEXT NOT NULL,
    exported_at     TEXT,               -- 水位.json exported_at
    calendar_start  TEXT,
    calendar_end    TEXT,
    n_topics        INTEGER,
    n_rows_in_csv   INTEGER,
    n_inserted      INTEGER,
    n_skipped       INTEGER
);
"""

# ── 相似度工具 ────────────────────────────────────────────────────────
def sim(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def build_clusters(events: dict[str, dict]) -> tuple[dict, dict]:
    """
    Union-Find 聚类。
    返回：
        primary_map:  {main_id -> primary_main_id}
        similar_map:  {main_id -> similar_group_id}  (仅 0.65-0.80 区间)
    """
    # 按 calendar_day 排序，保证最早的先出现
    mids = sorted(events.keys(), key=lambda m: (events[m]["calendar_day"], m))

    parent: dict[str, str] = {m: m for m in mids}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        parent[find(a)] = find(b)

    similar_pairs: list[tuple[str, str]] = []

    for i in range(len(mids)):
        for j in range(i + 1, len(mids)):
            s = sim(events[mids[i]]["topic_name"], events[mids[j]]["topic_name"])
            if s >= MERGE_THRESHOLD:
                union(mids[i], mids[j])
            elif s >= SIMILAR_THRESHOLD:
                similar_pairs.append((mids[i], mids[j]))

    # 每组选主版本：最早 calendar_day，同日取最小 main_id（字符串比较）
    groups: dict[str, list[str]] = defaultdict(list)
    for mid in mids:
        groups[find(mid)].append(mid)

    primary_map: dict[str, str] = {}
    for root, members in groups.items():
        primary = sorted(members, key=lambda m: (events[m]["calendar_day"], m))[0]
        for mid in members:
            primary_map[mid] = primary

    # similar_group_id：取两个 id 中较小的作为组标识
    similar_map: dict[str, str] = {}
    for a, b in similar_pairs:
        gid = f"{min(a, b)}-{max(a, b)}"
        similar_map[a] = gid
        similar_map[b] = gid

    return primary_map, similar_map


# ── 主逻辑 ────────────────────────────────────────────────────────────
def git_pull(repo_dir: Path) -> bool:
    """git pull，返回是否有更新。"""
    result = subprocess.run(
        ["git", "pull"], cwd=repo_dir,
        capture_output=True, text=True,
    )
    print(result.stdout.strip() or result.stderr.strip())
    return "Already up to date" not in result.stdout


def load_water(repo_dir: Path) -> dict:
    wf = repo_dir / WATER_FILE
    return json.loads(wf.read_text(encoding="utf-8")) if wf.exists() else {}


def load_csv(repo_dir: Path) -> list[dict]:
    csv_path = repo_dir / CSV_FILE
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def import_to_db(
    rows: list[dict],
    db_path: Path,
    water: dict,
    dry_run: bool = False,
) -> tuple[int, int]:
    """
    增量导入。返回 (n_inserted, n_skipped)。
    """
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 提取每个事件的元信息（去重 main_id）
    events: dict[str, dict] = {}
    for r in rows:
        mid = r["main_id"]
        if mid not in events:
            events[mid] = {
                "topic_name":  r["topic_name"],
                "calendar_day": r["calendar_day"],
            }

    # 聚类
    primary_map, similar_map = build_clusters(events)

    # 每个 primary_main_id 的股票集合（用于 is_followup 判断）
    primary_stocks: dict[str, set] = defaultdict(set)
    for r in rows:
        prim = primary_map[r["main_id"]]
        if r["main_id"] == prim:
            primary_stocks[prim].add(r["code"])

    if dry_run:
        # 打印聚类摘要
        from collections import Counter
        merged = sum(1 for m, p in primary_map.items() if m != p)
        print(f"[dry-run] 聚类结果: {len(events)} 个事件, {merged} 个次版本将挂靠主版本")
        print(f"[dry-run] 疑似相关对: {len(similar_map)//2} 组")
        return 0, 0

    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.executescript(DDL)

    inserted = skipped = 0
    with con:
        for r in rows:
            mid     = r["main_id"]
            code    = r["code"]
            prim    = primary_map[mid]
            is_fup  = 0

            # is_followup=1：次版本中主版本没有的股票
            if mid != prim and code not in primary_stocks[prim]:
                is_fup = 1

            similar_gid = similar_map.get(mid)

            cur = con.execute(
                """
                INSERT OR IGNORE INTO event_stocks (
                    main_id, code,
                    calendar_day, topic_name, heat, if_chance,
                    topic_update, paipai_update, event_page,
                    name, star_raw, star_score, assoc_note, direct_core,
                    layer, role_tag, industry1, industry2,
                    market_value, reason, stock_calendar, source_links,
                    primary_main_id, is_followup, similar_group_id,
                    imported_at
                ) VALUES (
                    ?,?,  ?,?,?,?,  ?,?,?,  ?,?,?,?,?,  ?,?,?,?,  ?,?,?,?,
                    ?,?,?,  ?
                )
                """,
                (
                    int(mid), code,
                    r["calendar_day"], r["topic_name"],
                    int(r["heat"]) if r["heat"].isdigit() else None,
                    int(r["if_chance"]) if r["if_chance"].isdigit() else 0,
                    r["topic_update"], r["paipai_update"], r["event_page"],
                    r["name"], r["star_raw"],
                    float(r["star_score"]) if r["star_score"] else None,
                    r["assoc_note"], r["direct_core"],
                    normalize_layer(r["layer"]), r["role_tag"], r["industry1"], r["industry2"],
                    r["market_value"], r["reason"], r["stock_calendar"],
                    r["source_links"],
                    int(prim), is_fup, similar_gid,
                    now,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                skipped += 1

        # 历史行回填：旧版本导入的 "** **" 等占位符也一并归一化成 NULL
        normalize_layer_column(con)

        # 记录导入日志
        con.execute(
            """
            INSERT INTO import_log
              (imported_at, exported_at, calendar_start, calendar_end,
               n_topics, n_rows_in_csv, n_inserted, n_skipped)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (
                now,
                water.get("exported_at"),
                water.get("calendar_start"),
                water.get("calendar_end"),
                water.get("n_topics"),
                len(rows),
                inserted,
                skipped,
            ),
        )

    con.close()
    return inserted, skipped


def check_only(repo_dir: Path, db_path: Path) -> None:
    """只打印当前数据状态，不导入。"""
    water = load_water(repo_dir)
    print(f"=== event-stocks-3d 当前状态 ===")
    print(f"  数据源路径  : {repo_dir}")
    print(f"  导出时间    : {water.get('exported_at', '未知')}")
    print(f"  日期范围    : {water.get('calendar_start')} ~ {water.get('calendar_end')}")
    print(f"  事件数      : {water.get('n_topics')}  行数: {water.get('n_rows')}")

    if db_path.exists():
        con = sqlite3.connect(db_path)
        total = con.execute("SELECT COUNT(*) FROM event_stocks").fetchone()[0]
        last = con.execute(
            "SELECT imported_at, calendar_end, n_inserted FROM import_log ORDER BY id DESC LIMIT 1"
        ).fetchone()
        con.close()
        print(f"\n=== SQLite 数据库 ({db_path}) ===")
        print(f"  总行数      : {total:,}")
        if last:
            print(f"  最后导入    : {last[0]}  日期至: {last[1]}  新增: {last[2]}")
    else:
        print(f"\n  数据库尚未创建: {db_path}")


def main() -> None:
    parser = argparse.ArgumentParser(description="event-stocks-3d → SQLite 增量导入")
    parser.add_argument("--db",       default=str(DEFAULT_DB), help="SQLite 路径")
    parser.add_argument("--repo",     default=str(REPO_DIR),   help="git 仓库路径")
    parser.add_argument("--no-pull",  action="store_true",     help="跳过 git pull")
    parser.add_argument("--check",    action="store_true",     help="只检查状态，不导入")
    parser.add_argument("--normalize-only", action="store_true",
                        help="只把历史行的占位符 layer 归一化为 NULL，不导入")
    parser.add_argument("--dry-run",  action="store_true",     help="只打印聚类结果，不写库")
    args = parser.parse_args()

    repo_dir = Path(args.repo)
    db_path  = Path(args.db)

    if args.normalize_only:
        if not db_path.exists():
            print(f"数据库不存在: {db_path}")
            sys.exit(1)
        con = sqlite3.connect(db_path)
        with con:
            normalized = normalize_layer_column(con)
        con.close()
        print(f"已把 {normalized} 行的占位符 layer 归一化为 NULL: {db_path}")
        return

    if args.check:
        check_only(repo_dir, db_path)
        return

    # git pull
    if not args.no_pull:
        print("git pull ...")
        git_pull(repo_dir)

    # 加载数据
    water = load_water(repo_dir)
    rows  = load_csv(repo_dir)
    print(f"读取 CSV: {len(rows)} 行  日期范围: {water.get('calendar_start')} ~ {water.get('calendar_end')}")

    # 导入
    n_ins, n_skip = import_to_db(rows, db_path, water, dry_run=args.dry_run)

    if not args.dry_run:
        print(f"导入完成 → 新增 {n_ins} 行，跳过(已存在) {n_skip} 行")
        print(f"数据库: {db_path}")

        # 同步备份 CSV 到 NAS（按日期命名）
        cal_end = water.get("calendar_end", "unknown").replace("-", "")
        nas_csv = Path("/nas/event-stocks-cj") / f"02_event_stocks_recent_3d_{cal_end}.csv"
        if not nas_csv.exists():
            import shutil
            shutil.copy2(repo_dir / CSV_FILE, nas_csv)
            shutil.copy2(repo_dir / WATER_FILE,
                         Path("/nas/event-stocks-cj") / f"水位_{cal_end}.json")
            print(f"已备份 CSV → {nas_csv}")


if __name__ == "__main__":
    main()
