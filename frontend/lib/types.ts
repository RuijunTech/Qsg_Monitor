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
  limit_times: number;
  time: string;
}

export interface Subscription {
  id: string;
  tenant_id: string;
  user_id: string;
  name: string;
  filter: SubscriptionFilter;
}
