/** 版本切换控制面类型（对应 service/app/scoring/schemas.py）。 */

export type TaskStatus =
  | 'CREATED'
  | 'PREPARING'
  | 'VALIDATING'
  | 'RUNNING_CANDIDATE'
  | 'VERIFYING'
  | 'READY_TO_SWITCH'
  | 'SWITCHING'
  | 'SUCCEEDED'
  | 'FAILED'
  | 'CANCELLED'
  | 'INTERRUPTED'
  | 'ROLLED_BACK';

export const TERMINAL_STATUSES: TaskStatus[] = [
  'SUCCEEDED',
  'FAILED',
  'CANCELLED',
  'INTERRUPTED',
  'ROLLED_BACK',
];

export interface StepInfo {
  step_name: string;
  status: string;
  attempt_count: number;
  started_at?: string | null;
  finished_at?: string | null;
  error?: string | null;
}

export interface TaskLogInfo {
  log_id: number;
  level: string;
  event_type: string;
  message: string;
  step_id?: string | null;
  details?: Record<string, unknown> | null;
  created_at: string;
}

export interface TaskLogPage {
  items: TaskLogInfo[];
  total: number;
  limit: number;
  offset: number;
}

export interface TaskDetail {
  task_id: string;
  operation: 'upgrade' | 'rollback';
  status: TaskStatus;
  base_release_id?: string | null;
  target_release_id?: string | null;
  created_by: string;
  created_at: string;
  updated_at: string;
  steps: StepInfo[];
  logs: TaskLogInfo[];
}

export interface RuntimeState {
  actual_release_id?: string | null;
  desired_release_id?: string | null;
  candidate_release_id?: string | null;
  previous_release_id?: string | null;
  activation_seq: number;
  state: string;
  active_factor_segment?: string | null;
  active_score_segment?: string | null;
  candidate_factor_segment?: string | null;
  candidate_score_segment?: string | null;
  active_task_id?: string | null;
  updated_at?: string | null;
}

export interface ReleaseInfo {
  release_id: string;
  factor_release_id: string;
  score_release_id: string;
  status: string;
  created_by: string;
  created_at: string;
}

export interface AliasInfo {
  factor_name: string;
  file_name: string;
  architecture: string;
  enabled: boolean;
}

export interface ValidationMetric {
  metric_name: string;
  actual_value?: number | null;
  threshold_value?: number | null;
  status: string;
  observed_at: string;
}

export interface UploadedFile {
  file_name: string;
  sha256: string;
  size: number;
  status: string;
}

export interface TaskStepSummary {
  step_name: string;
  step_order: number;
  status: string;
}

export interface CreateTaskResponse {
  task_id: string;
  operation: string;
  base_release_id?: string | null;
  target_release_id?: string | null;
  steps?: TaskStepSummary[];
}

export interface RuntimeInstance {
  runtime_id: string;
  task_id?: string | null;
  release_id: string;
  role: string;
  process_type: string;
  pid?: number | null;
  status: string;
  last_heartbeat_at?: string | null;
  started_at?: string | null;
  stopped_at?: string | null;
  heartbeat_age_ms?: number | null;
  stale?: boolean;
}

export interface RuntimeSegment {
  segment_id: string;
  task_id: string;
  release_id: string;
  role: string;
  shared_memory_name: string;
  start_seq: number;
  end_seq?: number | null;
  capacity: number;
  status: string;
  created_at: string;
  closed_at?: string | null;
  path?: string | null;
  size_bytes?: number | null;
  mtime_age_ms?: number | null;
  active: boolean;
  candidate: boolean;
  /** 该段是否仍被 runtime_state 引用（只有引用段才统计新鲜度） */
  tracked?: boolean;
  /** 引用段超过阈值未写入 */
  stale?: boolean | null;
}

export interface SupervisorProcess {
  name: string;
  pid: number;
  release_id?: string | null;
  task_id?: string | null;
  status: string;
  last_heartbeat_at?: string | null;
  restart_count?: number;
  exit_code?: number | null;
}

export interface RuntimeOverview {
  generated_at: string;
  state: RuntimeState;
  instances: RuntimeInstance[];
  segments: RuntimeSegment[];
  supervisor: {
    available: boolean;
    error?: string | null;
    processes: SupervisorProcess[];
  };
}

export const LOG_LEVELS = ['ALL', 'DEBUG', 'INFO', 'WARN', 'ERROR'] as const;
export type LogLevel = (typeof LOG_LEVELS)[number];

export const STATUS_LABELS: Record<TaskStatus, string> = {
  CREATED: '已创建',
  PREPARING: '准备中',
  VALIDATING: '校验中',
  RUNNING_CANDIDATE: '候选运行中',
  VERIFYING: '验证中',
  READY_TO_SWITCH: '待确认',
  SWITCHING: '切换中',
  SUCCEEDED: '已生效',
  FAILED: '失败',
  CANCELLED: '已取消',
  INTERRUPTED: '已中断',
  ROLLED_BACK: '已回滚',
};

export const METRIC_LABELS: Record<string, string> = {
  missing_ratio: '缺失率',
  invalid_output_ratio: '无效输出率',
  p95_latency_ms: 'p95 延迟(ms)',
  cpu_ratio: 'CPU 使用率',
  memory_ratio: '内存使用率',
  freshness_ms: '新鲜度(ms)',
  consecutive_nonempty: '连续非空轮数',
};
