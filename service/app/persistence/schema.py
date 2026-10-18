"""不可变状态落库的 SQLite 表结构。

表设计原则（见 docs/data_processing_migration_plan.md 第四节）：
- 所有表按 trade_date 分区/索引，便于按交易日排查。
- 只存"一旦生成就不改动的状态"（盘前静态数据 + 盘中首次生成后固定的事件/快照）。
- 幂等建表，服务启动时调用 init_immutable_db 确保库就绪。
"""

import sqlite3
from pathlib import Path

# 表结构 DDL（幂等 CREATE TABLE IF NOT EXISTS）
DDL = [
    # 股票基础信息（盘前加载，当日不变）
    """CREATE TABLE IF NOT EXISTS stock_basic (
        ts_code TEXT PRIMARY KEY,
        name TEXT,
        industry TEXT,
        list_status TEXT,
        lu_desc TEXT,
        updated_at TEXT
    )""",
    # 涨跌停（盘前加载，按 trade_date）
    """CREATE TABLE IF NOT EXISTS daily_limit (
        trade_date TEXT,
        ts_code TEXT,
        limit_type TEXT,
        limit_times INTEGER,
        close REAL,
        name TEXT,
        PRIMARY KEY(trade_date, ts_code)
    )""",
    # 连板（盘前计算）
    """CREATE TABLE IF NOT EXISTS consecutive_board (
        trade_date TEXT,
        ts_code TEXT,
        limit_times INTEGER,
        stage TEXT,
        PRIMARY KEY(trade_date, ts_code)
    )""",
    # 竞价涨停（09:25 固定）
    """CREATE TABLE IF NOT EXISTS auction_limit (
        trade_date TEXT,
        ts_code TEXT,
        bid_p REAL,
        bid_v INTEGER,
        upper_limit REAL,
        time TEXT,
        pre_close REAL,
        pct_chg REAL,
        amount REAL,
        PRIMARY KEY(trade_date, ts_code)
    )""",
    # 封板事件（不可变事件追加，不覆盖）
    """CREATE TABLE IF NOT EXISTS seal_event (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trade_date TEXT,
        ts_code TEXT,
        event_type TEXT,
        event_time TEXT,
        seal_amount REAL,
        is_one_word INTEGER,
        first_touch_time TEXT,
        first_seal_time TEXT
    )""",
    # K线（每根 bar 收盘后追加，不可变）
    """CREATE TABLE IF NOT EXISTS kline_bar (
        trade_date TEXT,
        ts_code TEXT,
        timeframe TEXT,
        bar_time TEXT,
        open REAL,
        high REAL,
        low REAL,
        close REAL,
        volume REAL,
        PRIMARY KEY(trade_date, ts_code, timeframe, bar_time)
    )""",
    # 股票最新状态（每只一条，封板状态/涨幅/封单差/首触/首封等可变状态，UPSERT）
    """CREATE TABLE IF NOT EXISTS stock_status (
        trade_date TEXT,
        ts_code TEXT,
        price REAL,
        pct_chg REAL,
        upper_limit REAL,
        lower_limit REAL,
        pre_close REAL,
        open REAL,
        high REAL,
        low REAL,
        bid_p1 REAL,
        bid_v1 REAL,
        ask_p1 REAL,
        ask_v1 REAL,
        is_sealed INTEGER,
        seal_state TEXT,
        seal_amount REAL,
        pending_vol_spread REAL,
        first_touch_time TEXT,
        first_seal_time TEXT,
        zhaban_count INTEGER,
        is_one_word INTEGER,
        updated_at TEXT,
        PRIMARY KEY(trade_date, ts_code)
    )""",
    # 策略打分（策略计算任务 → 策略输出端点 → 落库；看板得分/封板概率的唯一来源）
    """CREATE TABLE IF NOT EXISTS strategy_score (
        trade_date TEXT,
        ts_code TEXT,
        strategy_id TEXT,
        score REAL,
        seal_prob REAL,
        updated_at TEXT,
        release_id TEXT,
        task_id TEXT,
        activation_seq INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(trade_date, ts_code, strategy_id)
    )""",
    # 首板竞价快照（shm 行情 → 表 → 看板 SSE 流）
    # 列 = 前端展示的 tick 派生字段：time/pct_chg/amount/price 为实时列（每条 tick 覆盖），
    # auction_pct/auction_amount 为 <09:30 冻结列（之后不再更新）。见 docs/design/board/board-contract.md。
    """CREATE TABLE IF NOT EXISTS first_board_auction_snapshot (
        trade_date TEXT,
        ts_code TEXT,
        time TEXT,
        pct_chg REAL,
        amount REAL,
        price REAL,
        auction_pct REAL,
        auction_amount REAL,
        PRIMARY KEY(trade_date, ts_code)
    )""",
    # 首板盘中快照（shm 行情 → 表 → 合并进看板 SSE 流）。
    # 实时视图：仅当 tick_time >= 09:30 且 price >= 涨停价时该行存在，炸板即删。
    # auction_pct/auction_amount 为预留列，当前不填（恒 null）。
    """CREATE TABLE IF NOT EXISTS first_board_intraday_snapshot (
        trade_date TEXT,
        ts_code TEXT,
        time TEXT,
        pct_chg REAL,
        amount REAL,
        price REAL,
        auction_pct REAL,
        auction_amount REAL,
        PRIMARY KEY(trade_date, ts_code)
    )""",
    # 连板竞价05 快照（与首板竞价对称，池判据改为「昨日涨停」）。
    """CREATE TABLE IF NOT EXISTS consecutive_auction_snapshot (
        trade_date TEXT,
        ts_code TEXT,
        time TEXT,
        pct_chg REAL,
        amount REAL,
        price REAL,
        auction_pct REAL,
        auction_amount REAL,
        PRIMARY KEY(trade_date, ts_code)
    )""",
    # 连板盘中06 快照（与首板盘中对称，池判据改为「昨日涨停」；实时视图）。
    """CREATE TABLE IF NOT EXISTS consecutive_intraday_snapshot (
        trade_date TEXT,
        ts_code TEXT,
        time TEXT,
        pct_chg REAL,
        amount REAL,
        price REAL,
        auction_pct REAL,
        auction_amount REAL,
        PRIMARY KEY(trade_date, ts_code)
    )""",
    # 翘板模式04 快照（今日曾跌停 ∧ 已撬开；实时视图）。数据源：Python tick 流（挂 _consume_tick）。
    """CREATE TABLE IF NOT EXISTS tipping_mode_snapshot (
        trade_date TEXT,
        ts_code TEXT,
        time TEXT,
        pct_chg REAL,
        amount REAL,
        price REAL,
        auction_pct REAL,
        auction_amount REAL,
        PRIMARY KEY(trade_date, ts_code)
    )""",
    # 容量模式02 快照（流通市值≥50亿 ∧ 昨日成交额≥5亿 ∧ 今日涨幅≥7%；实时视图）。
    """CREATE TABLE IF NOT EXISTS capacity_mode_snapshot (
        trade_date TEXT,
        ts_code TEXT,
        time TEXT,
        pct_chg REAL,
        amount REAL,
        price REAL,
        auction_pct REAL,
        auction_amount REAL,
        PRIMARY KEY(trade_date, ts_code)
    )""",
    # 索引：按交易日+标的查封板事件
    """CREATE INDEX IF NOT EXISTS idx_seal_event_date
        ON seal_event(trade_date, ts_code)""",
    # MDBX 可用日期（本地行情库扫描结果，方便回放查询）
    """CREATE TABLE IF NOT EXISTS mdbx_dates (
        date TEXT PRIMARY KEY,
        db_path TEXT,
        size_mb REAL,
        updated_at TEXT
    )""",
]

# 增量列迁移：CREATE TABLE IF NOT EXISTS 不会给已存在的旧表补列，这里显式补齐。
MIGRATIONS: list[tuple[str, str, str]] = [
    # 异动原因（涨停原因）：Tushare limit_list_ths 涨停池 → kpl_list，盘前落库。
    ("stock_basic", "lu_desc", "TEXT"),
    ("auction_limit", "pre_close", "REAL"),
    ("auction_limit", "pct_chg", "REAL"),
    ("auction_limit", "amount", "REAL"),
    # 09-22 原型的 first_board_auction_snapshot 是旧 schema（bid_p/pre_close/...），
    # 新接口只增补两张冻结列，旧列保留但不再读写。
    ("first_board_auction_snapshot", "auction_pct", "REAL"),
    ("first_board_auction_snapshot", "auction_amount", "REAL"),
    # P4-03：分数来源可追溯（哪次激活/哪个 release 写的），旧行保留 NULL/0。
    ("strategy_score", "release_id", "TEXT"),
    ("strategy_score", "task_id", "TEXT"),
    ("strategy_score", "activation_seq", "INTEGER NOT NULL DEFAULT 0"),
]


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """给旧库补齐 MIGRATIONS 中声明的列（幂等）。"""
    for table, column, column_type in MIGRATIONS:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not existing or column in existing:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")


def init_immutable_db(db_path: str) -> None:
    """幂等初始化不可变状态库（建表 + 索引 + WAL 模式）。

    WAL 模式允许多读单写并发，busy_timeout 等待锁释放（默认 5s 太短，
    多写方并发时易 database is locked）。
    """
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
        for ddl in DDL:
            conn.execute(ddl)
        _ensure_columns(conn)
        conn.commit()
    finally:
        conn.close()
