export interface BoardRow {
  row_id: string;
  time: string | null;
  topics: string[] | null;
  reason: string | null;
  news?: string | null;
  code: string | null;
  name: string | null;
  pct_chg: number | null;
  score: number | null;
  seal_prob: number | null;
  amount: number | null;
  float_mv: number | null;
  price: number | null;
  auction_pct: number | null;
  auction_amount: number | null;
  hidden?: boolean | null;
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
  market_time: string;
  session: string;
  groups: BoardGroup[];
}
