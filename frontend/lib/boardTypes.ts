export interface BoardRow {
  row_id: string;
  time: string | null;
  topics: string[] | null;
  reason: string | null;
  news?: string | null;
  code: string | null;
  name: string | null;
  pct_chg: number | null;
  /** 兼容键：多模型切换前的旧列，仅过渡期保留；权威数据在 model_values。 */
  score?: number | null;
  seal_prob?: number | null;
  /** 多模型动态列值（D18/D26）：键为 column_key（如 limit_up_v1.score），只含 enabled 列。 */
  model_values?: Record<string, number | null>;
  amount: number | null;
  float_mv: number | null;
  price: number | null;
  auction_pct: number | null;
  auction_amount: number | null;
  hidden?: boolean | null;
  /** 当前是否封板（`stock_status.is_sealed`；无封板事件为 false）。表头封板率按可见行自算。 */
  is_sealed?: boolean | null;
  /** 涨停价（元）。供水端「隐藏涨停」过滤，非 13 列之一；缺失为 null。 */
  upper_limit?: number | null;
  /** 封单金额（元，bid_p1 × bid_v1）。当日为实时 tick 值，历史日期为封板事件时点值；缺失为 null。 */
  seal_amount?: number | null;
  /** 上一交易日涨跌幅（%，`daily[limit_date].pct_chg`）；缺失为 null。表头「昨日收益」按可见行等权平均。 */
}

/** 看板列描述（D18）：columns 响应项，驱动列序/列名/格式/排序。 */
export interface BoardColumn {
  key: string;
  label: string;
  base: boolean;
  display_order: number;
  sortable: boolean;
  /** 仅模型列携带（§5.5 词表：int / float:n / pct:n / prob / amount）；基础列渲染器按 key 内置。 */
  format?: string | null;
  unit?: string | null;
}

/** 昨日池今日：D-1 池子股票在 D 的等权平均涨幅。 */
export interface BoardPrevPool {
  avg_pct: number | null;
  /** 数据时点（YYYY-MM-DD HH:MM:SS）。 */
  updated_at: string | null;
  /** live = 实时；stored = 历史落库；kline = 按日 K 回算（不复权）。 */
  source: 'live' | 'stored' | 'kline' | string;
}

export interface BoardTableData {
  id: string;
  name: string;
  subtitle?: string;
  seal_rate: number | null;
  count: number;
  rows: BoardRow[];
  /** 昨日池今日；null/缺省表示无数据。 */
  prev_pool?: BoardPrevPool | null;
}

export interface BoardGroup {
  id: string;
  name: string;
  subtitle: string;
  tables: BoardTableData[];
  metrics?: {
    open_pct?: number | null;
    high_pct?: number | null;
    low_pct?: number | null;
    close_pct?: number | null;
    emotion?: string | null;
    status?: string | null;
    position?: string | null;
  };
  note?: string;
}

/** 日终终值表（model_score_close）的列元数据：label/format 复用看板列配置，未配置时以 key 兜底。 */
export interface BoardCloseOutput {
  key: string;
  model_id: string;
  output_name: string;
  label: string;
  format?: string | null;
  display_order?: number;
}

export interface BoardCloseScoreRow {
  ts_code: string;
  name?: string | null;
  /** 键为 column_key（如 limit_up_v1.score）；表里没有的输出不出键。 */
  values: Record<string, number | null>;
}

/** 帧内附带的 model_score_close 整块（只在该交易日有终值行时出现）。 */
export interface BoardCloseBlock {
  rows: number;
  trade_date: string;
  /** close_YYYYMMDD：区分 15:05 主跑与 15:40 coverage 轮。 */
  task_id?: string | null;
  updated_at?: string | null;
  outputs: BoardCloseOutput[];
  data: BoardCloseScoreRow[];
}

export interface BoardPanels {
  date: string;
  /** 全量列序（基础 11 列 + 模型列，D18）；columns 不变时广播帧去重不推帧。 */
  columns?: BoardColumn[];
  groups: BoardGroup[];
  /** 盘后终值表；无行时缺省（前端据此隐藏入口按钮）。 */
  model_score_close?: BoardCloseBlock;
}
