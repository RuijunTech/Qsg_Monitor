export interface SignalRecord {
  signal_id: string;
  symbol: string;
  timestamp: number;
  score: number;
  meta: Record<string, string>;
}

export interface StrategyRecord {
  strategy_id: string;
  symbol: string;
  timestamp: number;
  score: number;
  meta: Record<string, string>;
}

export type StreamRecord = SignalRecord | StrategyRecord;

export interface SubscriptionFilter {
  signal_ids?: string[] | null;
  strategy_ids?: string[] | null;
  symbols?: string[] | null;
  min_score?: number | null;
  record_kinds?: ('signal' | 'strategy')[];
}

export interface QuoteAlert {
  code: string;
  kind: 'pct_change_8' | 'open_board' | 'consecutive_board';
  price: number;
  pct: number;
  /** @deprecated 不再使用；首板/连板由 kind 区分 */
  limit_times?: number;
  time: string;
}

export interface SectorIndex {
  ts_code: string;
  name: string;
  pct_chg: number;   // 相对昨收涨跌幅%
  active_n: number;  // 有效成分股数
  member_n: number;  // 总成分股数
  active: boolean;
}

export interface SectorLeader {
  topic: string;     // 题材 ts_code
  leader: string;    // 龙头股 ts_code
  score: number;
}

export interface SectorUpdate {
  type: 'sector_update';
  indices: SectorIndex[];
  top_leaders: SectorLeader[];
}

export interface Subscription {
  id: string;
  tenant_id: string;
  user_id: string;
  name: string;
  filter: SubscriptionFilter;
}
