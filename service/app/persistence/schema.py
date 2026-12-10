"""不可变状态落库的 SQLite 表结构。

表设计原则（见 docs/data_processing_migration_plan.md 第四节）：
- 所有表按 trade_date 分区/索引，便于按交易日排查。
- 只存"一旦生成就不改动的状态"（盘前静态数据 + 盘中首次生成后固定的事件/快照）。
- 幂等建表，服务启动时调用 init_immutable_db 确保库就绪。
"""

import logging
import sqlite3
from pathlib import Path

logger = logging.getLogger(__name__)

# 首次触板/炸板事件日志（每票每天每类第一条）：249 参数整体存成一个大文本（JSON）。
#
# PK 含 ``event_type``：同一票同一天最多两行（``first_touch`` / ``first_break``），
# 写入侧用 ``INSERT OR IGNORE`` 保留每类的第一条。旧库（PK 只有 trade_date+ts_code）
# 由 :func:`_migrate_limit_up_log_events` 在初始化时重建。
_LIMIT_UP_LOG_DDL = """CREATE TABLE IF NOT EXISTS limit_up_first_log (
        trade_date TEXT NOT NULL,
        ts_code TEXT NOT NULL,
        event_type TEXT NOT NULL,
        name TEXT,
        tick_time TEXT,
        tick_ns INTEGER,
        price REAL,
        upper_limit REAL,
        pre_close REAL,
        pct_chg REAL,
        model_id TEXT,
        model_version TEXT,
        seal_prob REAL,
        feature_ts_event_ns INTEGER,
        feature_count INTEGER,
        feature_missing INTEGER,
        features_text TEXT,
        created_at TEXT,
        eval_at TEXT,
        eval_mode TEXT,
        PRIMARY KEY(trade_date, ts_code, event_type)
    )"""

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
    # 每只股票「最近一个实际交易日是否涨停」的最新状态（跳过停牌）。
    # 由 app.market.limit_state 维护：daily 有行=当天交易过，limit_list_d limit='U'=涨停；
    # daily 无行=停牌/未交易，不更新，保留上次交易日的状态。
    """CREATE TABLE IF NOT EXISTS stock_last_limit (
        ts_code TEXT PRIMARY KEY,
        last_trade_date TEXT,
        is_limit_up INTEGER,
        source TEXT NOT NULL DEFAULT 'unknown',
        updated_at TEXT NOT NULL
    )""",
    # 通用同步进度（limit_state 用它记录 state_as_of / 初始化参数）。
    """CREATE TABLE IF NOT EXISTS sync_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    # 竞价表 09:30 冻结：meta 标记该表已冻结（空列表也需要标记）+ 冻结成员。
    """CREATE TABLE IF NOT EXISTS auction_freeze_meta (
        trade_date TEXT NOT NULL,
        table_name TEXT NOT NULL,
        frozen_at TEXT NOT NULL,
        row_count INTEGER NOT NULL,
        PRIMARY KEY (trade_date, table_name)
    )""",
    """CREATE TABLE IF NOT EXISTS auction_frozen (
        trade_date TEXT NOT NULL,
        table_name TEXT NOT NULL,
        ts_code TEXT NOT NULL,
        frozen_at TEXT NOT NULL,
        PRIMARY KEY (trade_date, table_name, ts_code)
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
    # K线（历史数据保留；写入已停用——见 docs/plan_remove_quote_ingest.md Step 1）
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
        "close" REAL,
        next_day_price REAL,
        next_day_updated_at TEXT,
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
        "close" REAL,
        next_day_price REAL,
        next_day_updated_at TEXT,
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
        "close" REAL,
        next_day_price REAL,
        next_day_updated_at TEXT,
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
        "close" REAL,
        next_day_price REAL,
        next_day_updated_at TEXT,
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
        "close" REAL,
        next_day_price REAL,
        next_day_updated_at TEXT,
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
        "close" REAL,
        next_day_price REAL,
        next_day_updated_at TEXT,
        PRIMARY KEY(trade_date, ts_code)
    )""",
    # 用户策略快照（固定来源；看板「用户策略组」整行展示，不受封板概率门槛限制）。
    # 列与其余 6 张快照表一致；回放切换时**不清空**（非 shm/回放产物），但参与打分池。
    # 写入链路待外部接口：monitor 拉取名单 → 先删后插，行情列由服务按 shm 更新。
    """CREATE TABLE IF NOT EXISTS user_strategy_snapshot (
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
    # ── 多模型打分（multi-model-score-board-requirements.md §5）──
    # 最新结果表：一行 = (交易日, 标的, 模型, 输出字段)，UPSERT 仅保留最新（D13）。
    """CREATE TABLE IF NOT EXISTS model_score_latest (
        trade_date TEXT NOT NULL,
        ts_code TEXT NOT NULL,
        model_id TEXT NOT NULL,
        output_name TEXT NOT NULL,
        model_version TEXT,
        value REAL,
        input_ts REAL,
        produced_at REAL,
        updated_at TEXT,
        release_id TEXT,
        task_id TEXT,
        PRIMARY KEY(trade_date, ts_code, model_id, output_name)
    )""",
    # 首次触板/炸板事件日志（见 `_LIMIT_UP_LOG_DDL`）。
    _LIMIT_UP_LOG_DDL,
    # 盘后日终打分终值表（issue #58）：与 model_score_latest 同列，但语义是
    # 「当日最终权威分」——由盘后重放链路按模型整块事务替换写入（同日重跑覆盖）。
    """CREATE TABLE IF NOT EXISTS model_score_close (
        trade_date TEXT NOT NULL,
        ts_code TEXT NOT NULL,
        model_id TEXT NOT NULL,
        output_name TEXT NOT NULL,
        model_version TEXT,
        value REAL,
        input_ts REAL,
        produced_at REAL,
        updated_at TEXT,
        release_id TEXT,
        task_id TEXT,
        PRIMARY KEY(trade_date, ts_code, model_id, output_name)
    )""",
    # 模型登记表：Runner 启动读 + 60s 刷新，盘中版本变更拒绝生效（D16/D24）。
    """CREATE TABLE IF NOT EXISTS model_registry (
        model_id TEXT PRIMARY KEY,
        model_version TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        display_name TEXT,
        admission_output TEXT,
        expanded_path TEXT NOT NULL,
        entry TEXT NOT NULL,
        input_factors TEXT,
        timeout_s REAL,
        updated_at TEXT
    )""",
    # 看板模型列配置：columns 响应与 model_values 的键范围（D15/D18/D26）。
    """CREATE TABLE IF NOT EXISTS board_model_column (
        column_key TEXT PRIMARY KEY,
        model_id TEXT NOT NULL,
        output_name TEXT NOT NULL,
        label TEXT NOT NULL,
        display_order INTEGER NOT NULL,
        format TEXT,
        unit TEXT,
        sortable INTEGER NOT NULL DEFAULT 1,
        enabled INTEGER NOT NULL DEFAULT 1
    )""",
]

# 增量列迁移：CREATE TABLE IF NOT EXISTS 不会给已存在的旧表补列，这里显式补齐。
MIGRATIONS: list[tuple[str, str, str]] = [
    # 异动原因（涨停原因）：Tushare limit_list_ths 涨停池 → kpl_list，盘前落库。
    ("stock_basic", "lu_desc", "TEXT"),
    ("auction_limit", "pre_close", "REAL"),
    ("auction_limit", "pct_chg", "REAL"),
    ("auction_limit", "amount", "REAL"),
    # 09:25 竞价撮合价（= 当日开盘价）。与 bid_p（买一价）是两个事实，分开存：
    # 盘中表的「竞价涨停 + 开盘即涨停」排除判据要用撮合价，不能用买一价冒充。
    ("auction_limit", "open_price", "REAL"),
    # 09-22 原型的 first_board_auction_snapshot 是旧 schema（bid_p/pre_close/...），
    # 新接口只增补两张冻结列，旧列保留但不再读写。
    ("first_board_auction_snapshot", "auction_pct", "REAL"),
    ("first_board_auction_snapshot", "auction_amount", "REAL"),
    # P4-03：分数来源可追溯（哪次激活/哪个 release 写的），旧行保留 NULL/0。
    ("strategy_score", "release_id", "TEXT"),
    ("strategy_score", "task_id", "TEXT"),
    ("strategy_score", "activation_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("first_board_auction_snapshot", "close", "REAL"),
    ("first_board_auction_snapshot", "next_day_price", "REAL"),
    ("first_board_auction_snapshot", "next_day_updated_at", "TEXT"),
    ("first_board_intraday_snapshot", "close", "REAL"),
    ("first_board_intraday_snapshot", "next_day_price", "REAL"),
    ("first_board_intraday_snapshot", "next_day_updated_at", "TEXT"),
    ("consecutive_auction_snapshot", "close", "REAL"),
    ("consecutive_auction_snapshot", "next_day_price", "REAL"),
    ("consecutive_auction_snapshot", "next_day_updated_at", "TEXT"),
    ("consecutive_intraday_snapshot", "close", "REAL"),
    ("consecutive_intraday_snapshot", "next_day_price", "REAL"),
    ("consecutive_intraday_snapshot", "next_day_updated_at", "TEXT"),
    ("tipping_mode_snapshot", "close", "REAL"),
    ("tipping_mode_snapshot", "next_day_price", "REAL"),
    ("tipping_mode_snapshot", "next_day_updated_at", "TEXT"),
    ("capacity_mode_snapshot", "close", "REAL"),
    ("capacity_mode_snapshot", "next_day_price", "REAL"),
    ("capacity_mode_snapshot", "next_day_updated_at", "TEXT"),
]


def _ensure_columns(conn: sqlite3.Connection) -> None:
    """给旧库补齐 MIGRATIONS 中声明的列（幂等）。"""
    for table, column, column_type in MIGRATIONS:
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        if not existing or column in existing:
            continue
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {column_type}")


# 旧 `limit_up_first_log` 的全部列（迁移时按名拷贝，不含 event_type）。
_LIMIT_UP_LOG_OLD_COLUMNS = (
    "trade_date",
    "ts_code",
    "name",
    "tick_time",
    "tick_ns",
    "price",
    "upper_limit",
    "pre_close",
    "pct_chg",
    "model_id",
    "model_version",
    "seal_prob",
    "feature_ts_event_ns",
    "feature_count",
    "feature_missing",
    "features_text",
    "created_at",
)


def _migrate_limit_up_log_events(conn: sqlite3.Connection) -> bool:
    """把 `limit_up_first_log` 从「每票每天一行」升级为「每票每天每事件一行」。

    旧 PK = ``(trade_date, ts_code)`` 装不下同一天的 ``first_touch`` 与
    ``first_break``；SQLite 不支持改 PK，只能重建表。旧行的语义就是首次触板，
    统一补 ``event_type='first_touch'``。

    幂等：PK 已含 ``event_type`` 时直接返回 False；表不存在时按新结构建表。
    返回 True = 本次做了迁移。
    """
    info = list(conn.execute("PRAGMA table_info(limit_up_first_log)"))
    if not info:
        conn.execute(_LIMIT_UP_LOG_DDL)
        return False
    pk_columns = {row[1] for row in info if row[5]}
    if "event_type" in pk_columns:
        # 上次迁移中途崩溃可能残留临时表
        conn.execute("DROP TABLE IF EXISTS limit_up_first_log_migrate")
        return False

    conn.execute("DROP TABLE IF EXISTS limit_up_first_log_migrate")
    conn.execute("ALTER TABLE limit_up_first_log RENAME TO limit_up_first_log_migrate")
    conn.execute(_LIMIT_UP_LOG_DDL)
    columns = ", ".join(_LIMIT_UP_LOG_OLD_COLUMNS)
    conn.execute(
        f"INSERT INTO limit_up_first_log ({columns}, event_type) "
        f"SELECT {columns}, 'first_touch' FROM limit_up_first_log_migrate"
    )
    conn.execute("DROP TABLE limit_up_first_log_migrate")
    logger.info(
        "limit_up_first_log: 已迁移为事件表（旧行标记 event_type=first_touch）"
    )
    return True


def _migrate_limit_up_log_eval_columns(conn: sqlite3.Connection) -> None:
    """给 `limit_up_first_log` 补 ``eval_at`` / ``eval_mode`` 两列（幂等）。

    用于区分一行里的两套时间语义：
    - 事件元数据（``tick_time`` / ``price`` / ``pct_chg``）= 触板那一刻；
    - ``features_text`` / ``seal_prob`` = **收盘快照**（``eval_mode='close'``）。
    """
    info = {row[1] for row in conn.execute("PRAGMA table_info(limit_up_first_log)")}
    if not info:
        return
    for column in ("eval_at", "eval_mode"):
        if column not in info:
            conn.execute(f"ALTER TABLE limit_up_first_log ADD COLUMN {column} TEXT")


def seed_multi_score_defaults(conn: sqlite3.Connection) -> dict[str, int]:
    """多模型打分默认 seed（D28）：**只在表空时写入**，绝不覆盖已有配置。

    幂等：已有任何行（含运维手工改过的 enabled/label）时直接跳过。
    返回写入计数 {"model_registry": n, "board_model_column": n}。
    """
    from ..scoring import multi_contracts

    written = {"model_registry": 0, "board_model_column": 0}
    reg_rows = conn.execute("SELECT COUNT(*) FROM model_registry").fetchone()
    if reg_rows and reg_rows[0] == 0:
        from datetime import datetime
        from zoneinfo import ZoneInfo

        now = datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds")
        for row in multi_contracts.DEFAULT_MODEL_REGISTRY_ROWS:
            conn.execute(
                "INSERT INTO model_registry (model_id, model_version, enabled, "
                " display_name, admission_output, expanded_path, entry, "
                " input_factors, timeout_s, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    row["model_id"], row["model_version"], row["enabled"],
                    row["display_name"], row["admission_output"], row["expanded_path"],
                    row["entry"], row["input_factors"], row["timeout_s"], now,
                ),
            )
            written["model_registry"] += 1
    col_rows = conn.execute("SELECT COUNT(*) FROM board_model_column").fetchone()
    if col_rows and col_rows[0] == 0:
        for row in multi_contracts.DEFAULT_BOARD_COLUMN_ROWS:
            conn.execute(
                "INSERT INTO board_model_column (column_key, model_id, output_name, "
                " label, display_order, format, unit, sortable, enabled) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    row["column_key"], row["model_id"], row["output_name"],
                    row["label"], row["display_order"], row["format"],
                    row["unit"], row["sortable"], row["enabled"],
                ),
            )
            written["board_model_column"] += 1
    return written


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
        _migrate_limit_up_log_events(conn)
        _migrate_limit_up_log_eval_columns(conn)
        seed_multi_score_defaults(conn)
        conn.commit()
    finally:
        conn.close()
