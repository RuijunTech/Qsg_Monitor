'use client';

import { useEffect, useState, useCallback } from 'react';
import { authFetch } from '@/lib/authClient';

// ── 类型 ──────────────────────────────────────────────────────────────
export interface StockRow {
  ts_code:      string;
  code?:        string;
  name:         string;
  price:        number;
  pct_chg:      number;
  open?:        number;
  high?:        number;
  upper_limit?: number;
  bid_v1?:      number;
  bid_p1?:      number;
  seal_amount?: number;   // 万元
  is_touched?:  boolean;
  is_sealed?:   boolean;
  is_one_word?: boolean;
  seal_state?:  string;
  has_tick?:    boolean;
  // 昨日涨停专属
  limit_times?: number;
  prev_close?:  number;
  // 其他
  [key: string]: unknown;
}

// ── 颜色工具 ─────────────────────────────────────────────────────────
const pctColor = (v: number) => v > 0 ? '#c0392b' : v < 0 ? '#27ae60' : '#555';
const pctStr   = (v: number) => `${v > 0 ? '+' : ''}${v.toFixed(2)}%`;
const fmtAmt   = (v: number) => {
  if (!v) return '-';
  if (v >= 10000) return `${(v / 10000).toFixed(1)}亿`;
  if (v >= 1)     return `${v.toFixed(0)}万`;
  return `${v.toFixed(2)}万`;
};
const sealTag = (s: string) => {
  if (!s) return null;
  const color = s.includes('首封') ? '#c0392b'
              : s.includes('炸板') ? '#e67e22'
              : s.includes('回封') ? '#8e44ad'
              : '#888';
  return <span style={{ color, fontSize: 11, marginLeft: 4 }}>{s}</span>;
};

// ── 通用表格组件 ──────────────────────────────────────────────────────
interface ColDef {
  key: string;
  label: string;
  width?: number;
  render?: (row: StockRow) => React.ReactNode;
}

function StockTable({ title, rows, cols, loading, badge }: {
  title:   string;
  rows:    StockRow[];
  cols:    ColDef[];
  loading: boolean;
  badge?:  string;
}) {
  return (
    <div style={{ marginBottom: 28 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 6 }}>
        <h2 style={{ margin: 0, fontSize: 16 }}>{title}</h2>
        <span style={{
          background: '#eee', borderRadius: 10,
          padding: '1px 8px', fontSize: 12, color: '#555',
        }}>
          {loading ? '加载中…' : `${rows.length} 只`}
        </span>
        {badge && <span style={{ fontSize: 12, color: '#888' }}>{badge}</span>}
      </div>
      <div style={{ overflowX: 'auto' }}>
        <table style={{
          borderCollapse: 'collapse', width: '100%',
          fontSize: 13, fontFamily: 'monospace',
        }}>
          <thead>
            <tr style={{ background: '#f5f5f5' }}>
              {cols.map(c => (
                <th key={c.key} style={{
                  padding: '4px 8px', textAlign: 'left',
                  borderBottom: '1px solid #ddd', whiteSpace: 'nowrap',
                  width: c.width,
                }}>{c.label}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 && !loading && (
              <tr><td colSpan={cols.length} style={{ padding: 8, color: '#aaa' }}>
                暂无数据（非交易时段或尚未触发）
              </td></tr>
            )}
            {rows.map((row, i) => (
              <tr key={row.ts_code} style={{ background: i % 2 === 0 ? '#fff' : '#fafafa' }}>
                {cols.map(c => (
                  <td key={c.key} style={{
                    padding: '3px 8px', borderBottom: '1px solid #eee',
                    whiteSpace: 'nowrap',
                  }}>
                    {c.render ? c.render(row) : String(row[c.key] ?? '-')}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

// ── 列定义 ────────────────────────────────────────────────────────────
const COL_STOCK: ColDef = {
  key: 'ts_code', label: '股票',
  render: (r) => (
    <span>
      <span style={{ fontWeight: 'bold' }}>{r.name || r.ts_code}</span>
      <span style={{ color: '#aaa', fontSize: 11, marginLeft: 4 }}>{r.code || r.ts_code.split('.')[0]}</span>
    </span>
  ),
};

const COL_PRICE: ColDef = {
  key: 'price', label: '现价',
  render: (r) => r.price ? r.price.toFixed(2) : '-',
};

const COL_PCT: ColDef = {
  key: 'pct_chg', label: '涨幅',
  render: (r) => (
    <span style={{ color: pctColor(r.pct_chg), fontWeight: 'bold' }}>
      {pctStr(r.pct_chg)}
    </span>
  ),
};

const COL_SEAL_STATE: ColDef = {
  key: 'seal_state', label: '封板状态',
  render: (r) => sealTag(r.seal_state || ''),
};

const COL_SEAL_AMT: ColDef = {
  key: 'seal_amount', label: '封单金额',
  render: (r) => fmtAmt(r.seal_amount || 0),
};

const COL_UPPER: ColDef = {
  key: 'upper_limit', label: '涨停价',
  render: (r) => r.upper_limit ? r.upper_limit.toFixed(2) : '-',
};

const COL_OPEN: ColDef = {
  key: 'open', label: '开盘价',
  render: (r) => r.open ? r.open.toFixed(2) : '-',
};

// ── 昨日涨停表格 ──────────────────────────────────────────────────────
const COLS_YESTERDAY: ColDef[] = [
  COL_STOCK,
  { key: 'limit_times', label: '昨连板', render: (r) => r.limit_times ? `第${r.limit_times}板` : '-' },
  { key: 'prev_close', label: '昨收/涨停价', render: (r) => (r.prev_close || 0).toFixed(2) },
  COL_PRICE, COL_PCT,
  COL_SEAL_STATE, COL_SEAL_AMT,
  { key: 'has_tick', label: '有行情', render: (r) => r.has_tick ? '✓' : '—' },
];

// ── 今日触板表格 ──────────────────────────────────────────────────────
const COLS_TOUCHED: ColDef[] = [
  COL_STOCK,
  COL_PCT, COL_PRICE,
  COL_OPEN, COL_UPPER,
  COL_SEAL_STATE, COL_SEAL_AMT,
  { key: 'limit_times', label: '连板', render: (r) => r.limit_times ? `${r.limit_times}板` : '-' },
];

// ── 今日一字板表格 ────────────────────────────────────────────────────
const COLS_ONE_WORD: ColDef[] = [
  COL_STOCK,
  COL_PCT, COL_PRICE,
  { key: 'open', label: '开盘价=涨停价', render: (r) => r.open?.toFixed(2) || '-' },
  COL_SEAL_AMT,
  { key: 'bid_v1', label: '买一量(万股)', render: (r) => r.bid_v1 ? (r.bid_v1 / 10000).toFixed(0) : '-' },
  { key: 'limit_times', label: '连板', render: (r) => r.limit_times ? `${r.limit_times}板` : '-' },
];

// ── 主 Hook ───────────────────────────────────────────────────────────
function useMarketData(autoRefresh = true) {
  const [yesterdayLimit, setYesterdayLimit] = useState<StockRow[]>([]);
  const [touchedToday,   setTouchedToday]   = useState<StockRow[]>([]);
  const [oneWordBoard,   setOneWordBoard]    = useState<StockRow[]>([]);
  const [loading,        setLoading]         = useState(true);
  const [lastUpdate,     setLastUpdate]      = useState('');

  const fetchAll = useCallback(async () => {
    try {
      const [r1, r2, r3] = await Promise.all([
        authFetch('/market/yesterday-limit'),
        authFetch('/market/touched-today'),
        authFetch('/market/one-word-board'),
      ]);
      if (r1.ok) {
        const d = await r1.json();
        setYesterdayLimit(d.stocks.map((s: StockRow) => ({
          ...s, prev_close: s.prev_close ?? s['prev_close'],
        })));
      }
      if (r2.ok) setTouchedToday((await r2.json()).stocks);
      if (r3.ok) setOneWordBoard((await r3.json()).stocks);
      setLastUpdate(new Date().toLocaleTimeString('zh-CN'));
    } catch { /* ignore */ } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    fetchAll();
    if (!autoRefresh) return;
    const timer = setInterval(fetchAll, 3000);  // 3秒刷新
    return () => clearInterval(timer);
  }, [fetchAll, autoRefresh]);

  return { yesterdayLimit, touchedToday, oneWordBoard, loading, lastUpdate, refresh: fetchAll };
}

// ── 导出组件 ─────────────────────────────────────────────────────────
export default function MarketTables() {
  const { yesterdayLimit, touchedToday, oneWordBoard, loading, lastUpdate } = useMarketData();

  return (
    <div>
      <div style={{ fontSize: 12, color: '#888', marginBottom: 12 }}>
        最后更新：{lastUpdate || '—'}（每3秒自动刷新）
      </div>

      <StockTable
        title="① 昨日涨停 — 今日表现"
        rows={yesterdayLimit}
        cols={COLS_YESTERDAY.map(c => c.key === 'prev_close'
          ? { ...c, key: 'prev_close', render: (r) => (r.prev_close as number || 0).toFixed(2) }
          : c
        )}
        loading={loading}
        badge="含炸板/跌停"
      />

      <StockTable
        title="② 今日触板 — 按涨幅排序"
        rows={touchedToday}
        cols={COLS_TOUCHED}
        loading={loading}
        badge="9:30后 high≥涨停价"
      />

      <StockTable
        title="③ 今日一字板"
        rows={oneWordBoard}
        cols={COLS_ONE_WORD}
        loading={loading}
        badge="open=涨停价"
      />
    </div>
  );
}
