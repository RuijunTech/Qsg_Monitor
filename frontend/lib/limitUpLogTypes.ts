/** `limit_up_first_log` 展示页的类型（对应后端 `app/board/first_log.py`）。 */

/** `/board/limit-up-log/dates` 的一项：有日志的交易日与当日触板/炸板行数。 */
export interface LimitUpLogDateOption {
  trade_date: string; // YYYYMMDD
  rows: number;
  first_touch: number;
  first_break: number;
}

/** 日志事件类型：首次触板 / 首次触板后的首次炸板。 */
export type LimitUpLogEvent = 'first_touch' | 'first_break' | (string & {});

/** 一行首次事件日志（列表接口，不含 249 参数明细）。 */
export interface LimitUpLogRow {
  trade_date: string;
  ts_code: string;
  event_type: LimitUpLogEvent;
  name: string | null;
  tick_time: string | null;
  tick_ns: number | null;
  price: number | null;
  upper_limit: number | null;
  pre_close: number | null;
  pct_chg: number | null;
  model_id: string | null;
  model_version: string | null;
  seal_prob: number | null;
  feature_ts_event_ns: number | null;
  feature_count: number | null;
  feature_missing: number | null;
  created_at: string | null;
  /** 合并视图（collapse=True）下同一票的首次炸板信息；无炸板为 null。 */
  break_tick_time?: string | null;
  break_price?: number | null;
  break_pct_chg?: number | null;
}

export interface LimitUpLogSummary {
  /** 返回行数（collapse=True 时=去重后的股票数）。 */
  rows: number;
  /** 原始事件行数（每票最多触板/炸板两行）。 */
  raw_rows: number;
  first_touch: number;
  first_break: number;
  /** 因同一股票合并而去掉的行数（raw_rows - rows）。 */
  merged: number;
  /** 封板概率阈值过滤掉的行数（合并后）。 */
  filtered_out: number;
  /** 本次生效的阈值（0~1）；null = 不过滤。 */
  min_seal_prob: number | null;
}

/** `/board/limit-up-log?date=` 的响应。 */
export interface LimitUpLogPayload {
  date: string;
  rows: LimitUpLogRow[];
  summary: LimitUpLogSummary;
}

/** `/board/limit-up-log/features` 的响应：单行 249 参数（按需展开时取）。 */
export interface LimitUpLogFeatures {
  date: string;
  ts_code: string;
  event_type: LimitUpLogEvent;
  feature_count: number;
  feature_missing: number;
  /** `{signal.field: value}`，顺序即模型输入顺序；参数缺失时 null。 */
  features: Record<string, number | null> | null;
}
