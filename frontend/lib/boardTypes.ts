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

export interface BoardTableData {
  id: string;
  name: string;
  subtitle?: string;
  seal_rate: number | null;
  count: number;
  rows: BoardRow[];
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

export interface BoardPanels {
  date: string;
  /** 全量列序（基础 11 列 + 模型列，D18）；columns 不变时广播帧去重不推帧。 */
  columns?: BoardColumn[];
  groups: BoardGroup[];
}
