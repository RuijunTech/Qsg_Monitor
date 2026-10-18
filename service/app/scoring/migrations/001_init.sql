-- 001_init：打分运行时控制库初始表结构（设计 §10，12 张表）。
--
-- 约定：
-- - 时间列统一 TEXT，ISO-8601 UTC（毫秒），默认由 SQLite 生成；
-- - 表 ID 统一 TEXT（UUID），步骤/日志/验证结果用自增整数便于排序分页；
-- - 状态字段只存字符串，合法取值由 `app/scoring/workflow.py` 的状态机负责，
--   不在这里用 CHECK 固化，避免状态机演进时改库。

-- 迁移记录（由 control_db.apply_migrations 维护）
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- 10.1 上传会话：一次上传的暂存目录与文件哈希
CREATE TABLE IF NOT EXISTS upload_sessions (
    upload_session_id TEXT PRIMARY KEY,
    operator_id TEXT NOT NULL,
    factor_file_path TEXT,
    score_file_path TEXT,
    factor_sha256 TEXT,
    score_sha256 TEXT,
    status TEXT NOT NULL DEFAULT 'STAGING',
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_upload_sessions_status
    ON upload_sessions (status, created_at);

-- 10.2 完整 release（因子 release + score release 的不可变绑定）
CREATE TABLE IF NOT EXISTS releases (
    release_id TEXT PRIMARY KEY,
    factor_release_id TEXT NOT NULL,
    score_release_id TEXT NOT NULL,
    factor_schema_version INTEGER NOT NULL,
    score_input_schema_version INTEGER NOT NULL,
    score_output_schema_version INTEGER NOT NULL,
    manifest_path TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'READY',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_releases_created_at ON releases (created_at);

-- 10.3 切换/回滚任务
CREATE TABLE IF NOT EXISTS workflow_tasks (
    task_id TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    base_release_id TEXT,
    target_release_id TEXT,
    status TEXT NOT NULL,
    current_step TEXT,
    parent_task_id TEXT,
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_workflow_tasks_status
    ON workflow_tasks (status, created_at);

-- 10.4 步骤当前状态（每个任务 12 个固定步骤，未涉及标 SKIPPED）
CREATE TABLE IF NOT EXISTS workflow_steps (
    step_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL REFERENCES workflow_tasks (task_id) ON DELETE CASCADE,
    step_name TEXT NOT NULL,
    step_order INTEGER NOT NULL,
    status TEXT NOT NULL,
    attempt_count INTEGER NOT NULL DEFAULT 0,
    retryable INTEGER NOT NULL DEFAULT 1,
    last_error TEXT,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE (task_id, step_name)
);
CREATE INDEX IF NOT EXISTS idx_workflow_steps_task
    ON workflow_steps (task_id, step_order);

-- 10.5 每次步骤执行（同一 task + step 可多次 attempt）
CREATE TABLE IF NOT EXISTS workflow_step_attempts (
    attempt_id TEXT PRIMARY KEY,
    step_id TEXT NOT NULL REFERENCES workflow_steps (step_id) ON DELETE CASCADE,
    attempt_no INTEGER NOT NULL,
    status TEXT NOT NULL,
    result_json TEXT,
    error TEXT,
    started_at TEXT,
    finished_at TEXT,
    UNIQUE (step_id, attempt_no)
);

-- 10.6 过程日志（步骤状态/尝试结果之外的细粒度事件）
CREATE TABLE IF NOT EXISTS task_logs (
    log_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES workflow_tasks (task_id) ON DELETE CASCADE,
    step_id TEXT,
    level TEXT NOT NULL,
    event_type TEXT NOT NULL,
    message TEXT NOT NULL,
    details_json TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_task_logs_task ON task_logs (task_id, log_id);

-- 10.7 验证指标（只存实际参与判定的指标，不做统计对比——决策 D2）
CREATE TABLE IF NOT EXISTS validation_results (
    validation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES workflow_tasks (task_id) ON DELETE CASCADE,
    release_id TEXT NOT NULL,
    metric_name TEXT NOT NULL,
    actual_value REAL,
    threshold_value REAL,
    status TEXT NOT NULL,
    observed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_validation_results_task
    ON validation_results (task_id, metric_name);

-- 10.8 单例运行状态（唯一权威控制状态）
CREATE TABLE IF NOT EXISTS runtime_state (
    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
    desired_release_id TEXT,
    actual_release_id TEXT,
    candidate_release_id TEXT,
    previous_release_id TEXT,
    active_task_id TEXT,
    active_factor_segment TEXT,
    candidate_factor_segment TEXT,
    active_score_segment TEXT,
    candidate_score_segment TEXT,
    activation_seq INTEGER NOT NULL DEFAULT 0,
    generation INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'STOPPED',
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- 10.9 受管进程实例（正式/候选、因子进程/Python Runner）
CREATE TABLE IF NOT EXISTS runtime_instances (
    runtime_id TEXT PRIMARY KEY,
    task_id TEXT,
    release_id TEXT NOT NULL,
    role TEXT NOT NULL,
    process_type TEXT NOT NULL,
    pid INTEGER,
    factor_shared_memory TEXT,
    score_shared_memory TEXT,
    score_segment_id TEXT,
    status TEXT NOT NULL,
    last_heartbeat_at TEXT,
    started_at TEXT,
    stopped_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_runtime_instances_role
    ON runtime_instances (role, status);

-- 10.10 分数共享内存段
CREATE TABLE IF NOT EXISTS score_segments (
    segment_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    release_id TEXT NOT NULL,
    role TEXT NOT NULL,
    shared_memory_name TEXT NOT NULL UNIQUE,
    start_seq INTEGER NOT NULL DEFAULT 0,
    end_seq INTEGER,
    capacity INTEGER NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    closed_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_score_segments_task ON score_segments (task_id, role);

-- 10.11 分数段消费位点
CREATE TABLE IF NOT EXISTS score_consumer_state (
    consumer_name TEXT NOT NULL,
    segment_id TEXT NOT NULL,
    last_seq INTEGER NOT NULL DEFAULT 0,
    last_activation_seq INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (consumer_name, segment_id)
);

-- 10.12 上传文件名 → 规范 factor_name 映射
CREATE TABLE IF NOT EXISTS factor_file_aliases (
    filename TEXT PRIMARY KEY,
    factor_name TEXT NOT NULL UNIQUE,
    architecture TEXT NOT NULL,
    abi_version INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
