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
  seal_amount?: number;
  is_touched?:  boolean;
  is_sealed?:   boolean;
  is_one_word?: boolean;
  seal_state?:  string;
  has_tick?:    boolean;
  limit_times?: number;
  prev_close?:  number;
  // 连板专属
  prev_times?:  number;
  today_n?:     number;
  stage?:       string;
  // 题材/新闻
  topics?:      string[];
  news?:        string;
  [key: string]: unknown;
}

// ── 工具函数 ──────────────────────────────────────────────────────────
const pctColor = (v: number) => v > 0 ? '#c0392b' : v < 0 ? '#27ae60' : '#777';
const pctStr   = (v: number) => `${v > 0 ? '+' : ''}${v.toFixed(2)}%`;
const fmtAmt   = (v?: number) => {
  if (!v) return '-';
  if (v >= 10000) return `${(v / 10000).toFixed(1)}亿`;
  if (v >= 1)     return `${v.toFixed(0)}万`;
  return `${v.toFixed(2)}万`;
};

/** 股票代码列：6位纯数字 + 中文名（必须都有） */
const StockCell = ({ row }: { row: StockRow }) => {
  const code = (row.code || row.ts_code.split('.')[0]).replace(/\.(SH|SZ|BJ)$/i, '');
  const name = row.name || '';
  return (
    <span>
      <span style={{ fontWeight: 'bold', fontFamily: 'monospace' }}>{code}</span>
      {name && <span style={{ marginLeft: 5, color: '#333' }}>{name}</span>}
    </span>
  );
};

/** 涨幅列 */
const PctCell = ({ v }: { v: number }) => (
  <span style={{ color: pctColor(v), fontWeight: 'bold' }}>{pctStr(v)}</span>
);

/** 封板状态 */
const SealTag = ({ s }: { s?: string }) => {
  if (!s) return null;
  const color = s.includes('首封') ? '#c0392b'
              : s.includes('炸板') ? '#e67e22'
              : s.includes('回封') ? '#8e44ad'
              : '#888';
  return <span style={{ color, fontSize: 11, marginLeft: 3 }}>{s}</span>;
};

/** 题材标签列表 */
const TopicsCell = ({ topics }: { topics?: string[] }) => {
  if (!topics?.length) return <span style={{ color: '#ccc' }}>-</span>;
  return (
    <span>
      {topics.slice(0, 2).map((t, i) => (
        <span key={i} style={{
          display: 'inline-block', background: '#eef4ff', color: '#2471a3',
          borderRadius: 3, padding: '1px 5px', fontSize: 11,
          marginRight: 3, whiteSpace: 'nowrap',
        }}>{t}</span>
      ))}
    </span>
  );
};

/** 新闻列 */
const NewsCell = ({ news }: { news?: string }) => {
  if (!news) return <span style={{ color: '#ccc' }}>-</span>;
  return <span style={{ fontSize: 12, color: '#555' }} title={news}>{news}</span>;
};

// ── 列定义类型 ────────────────────────────────────────────────────────
interface ColDef {
  key:    string;
  label:  string;
  width?: number | string;
  render: (row: StockRow) => React.ReactNode;
}

// ── 通用表格 ──────────────────────────────────────────────────────────
function StockTable({ title, rows, cols, loading, note }: {
  title:   string;
  rows:    StockRow[];
  cols:    ColDef[];
  loading: boolean;
  note?:   string;
}) {
  return (
    <div style={{ marginBottom: 28 }}>
      <div style={{ display: 'flex', alignItems: 'baseline', gap: 10, marginBottom: 6 }}>
        <h2 style={{ margin: 0, fontSize: 15, fontWeight: 'bold' }}>{title}</h2>
        <span style={{ background: '#f0f0f0', borderRadius: 8, padding: '1px 8px', fontSize: 12, color: '#666' }}>
          {loading ? '加载中…' : `${rows.length} 只`}
        </span>
        {note && <span style={{ fontSize: 12, color: '#aaa' }}>{note}</span>}
      </div>
      <div style={{ overflowX: 'auto' }}>
        <table style={{ borderCollapse: 'collapse', width: '100%', fontSize: 13 }}>
          <thead>
            <tr style={{ background: '#f8f8f8', borderBottom: '2px solid #e0e0e0' }}>
              {cols.map(c => (
                <th key={c.key} style={{
                  padding: '5px 8px', textAlign: 'left',
                  whiteSpace: 'nowrap', fontWeight: 600, color: '#444',
                  width: c.width,
                }}>{c.label}</th>
              ))}
            </tr>
          </thead>
          <tbody>
            {rows.length === 0 && !loading && (
              <tr><td colSpan={cols.length}
                style={{ padding: '12px 8px', color: '#aaa', textAlign: 'center' }}>
                暂无数据（非交易时段或尚未发生）
              </td></tr>
            )}
            {rows.map((row, i) => (
              <tr key={row.ts_code}
                style={{
                  background: i % 2 === 0 ? '#fff' : '#fafafa',
                  borderBottom: '1px solid #efefef',
                }}>
                {cols.map(c => (
                  <td key={c.key} style={{ padding: '4px 8px', whiteSpace: 'nowrap' }}>
                    {c.render(row)}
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

// ── 各表格列定义 ──────────────────────────────────────────────────────

/** 公共列 */
const C_STOCK:     ColDef = { key: 'stock',      label: '股票',     width: 160, render: (r) => <StockCell row={r} /> };
const C_PRICE:     ColDef = { key: 'price',      label: '现价',     width: 70,  render: (r) => <span>{(r.price||0).toFixed(2)}</span> };
const C_PCT:       ColDef = { key: 'pct_chg',    label: '涨幅',     width: 70,  render: (r) => <PctCell v={r.pct_chg} /> };
const C_SEAL_ST:   ColDef = { key: 'seal_state', label: '封板状态',  width: 90,  render: (r) => <SealTag s={r.seal_state} /> };
const C_SEAL_AMT:  ColDef = { key: 'seal_amt',   label: '封单金额',  width: 80,  render: (r) => <>{fmtAmt(r.seal_amount)}</> };
const C_TOPICS:    ColDef = { key: 'topics',     label: '题材',     width: 180, render: (r) => <TopicsCell topics={r.topics} /> };
const C_NEWS:      ColDef = { key: 'news',       label: '新闻事件',  width: 220, render: (r) => <NewsCell news={r.news} /> };
const C_UPPER:     ColDef = { key: 'upper',      label: '涨停价',    width: 70,  render: (r) => <span style={{color:'#999'}}>{(r.upper_limit||0).toFixed(2)}</span> };

// ① 昨日涨停今日表现
const COLS_YESTERDAY: ColDef[] = [
  C_STOCK,
  { key: 'lt', label: '昨板数', width: 55,
    render: (r) => <span style={{ color: '#e67e22', fontWeight: 'bold' }}>
      {r.limit_times ? `第${r.limit_times}板` : '-'}
    </span>
  },
  { key: 'prev_close', label: '昨收/涨停价', width: 90,
    render: (r) => <span style={{ color: '#888' }}>{(r.prev_close||0).toFixed(2)}</span>
  },
  C_PRICE, C_PCT, C_SEAL_ST, C_SEAL_AMT,
  { key: 'has_tick', label: '行情', width: 40,
    render: (r) => r.has_tick
      ? <span style={{ color: 'green' }}>✓</span>
      : <span style={{ color: '#ddd' }}>—</span>
  },
];

// ② 今日触板
const COLS_TOUCHED: ColDef[] = [
  C_STOCK,
  C_PCT, C_PRICE, C_UPPER, C_SEAL_ST, C_SEAL_AMT,
  { key: 'lt2', label: '昨连板', width: 55,
    render: (r) => r.limit_times
      ? <span style={{ color: '#e67e22' }}>{r.limit_times}板</span>
      : <span style={{ color: '#ccc' }}>-</span>
  },
];

// ③ 开盘涨停（一字板）
const COLS_ONE_WORD: ColDef[] = [
  C_STOCK,
  C_PCT, C_PRICE, C_SEAL_AMT,
  { key: 'bv1', label: '买一(万股)', width: 80,
    render: (r) => r.bid_v1 ? <span>{(r.bid_v1/10000).toFixed(0)}</span> : <span style={{color:'#ccc'}}>-</span>
  },
  { key: 'lt3', label: '昨连板', width: 55,
    render: (r) => r.limit_times
      ? <span style={{ color: '#e67e22' }}>{r.limit_times}板</span>
      : <span style={{ color: '#ccc' }}>-</span>
  },
  C_TOPICS, C_NEWS,
];

// ④ 连板标的
const COLS_CONSECUTIVE: ColDef[] = [
  C_STOCK,
  { key: 'stage', label: '进板', width: 65,
    render: (r) => <span style={{
      color: '#fff', background: r.today_n && r.today_n >= 3 ? '#c0392b' : '#e67e22',
      borderRadius: 4, padding: '1px 7px', fontWeight: 'bold', fontSize: 12,
    }}>{r.stage || '-'}</span>
  },
  C_PRICE, C_PCT,
  { key: 'prev_close2', label: '昨收', width: 70,
    render: (r) => <span style={{ color: '#888' }}>{(r.prev_close||0).toFixed(2)}</span>
  },
  C_SEAL_ST, C_SEAL_AMT,
  C_TOPICS, C_NEWS,
];

// ── 数据 Hook ─────────────────────────────────────────────────────────
function useMarketData(autoRefresh = true) {
  const [yesterdayFirst,  setYesterdayFirst]   = useState<StockRow[]>([]);
  const [yesterdayConsec, setYesterdayConsec]  = useState<StockRow[]>([]);
  const [touchedToday,    setTouchedToday]     = useState<StockRow[]>([]);
  const [oneWordBoard,    setOneWordBoard]      = useState<StockRow[]>([]);
  const [consecutiveBoard,setConsecutiveBoard] = useState<StockRow[]>([]);
  const [loading,         setLoading]          = useState(true);
  const [lastUpdate,      setLastUpdate]       = useState('');

  const fetchAll = useCallback(async () => {
    try {
      const [r1, r2, r3, r4, r5] = await Promise.all([
        authFetch('/market/yesterday-first-board'),
        authFetch('/market/yesterday-consecutive'),
        authFetch('/market/touched-today'),
        authFetch('/market/one-word-board'),
        authFetch('/market/consecutive-board'),
      ]);
      if (r1.ok) setYesterdayFirst((await r1.json()).stocks);
      if (r2.ok) setYesterdayConsec((await r2.json()).stocks);
      if (r3.ok) setTouchedToday((await r3.json()).stocks);
      if (r4.ok) setOneWordBoard((await r4.json()).stocks);
      if (r5.ok) setConsecutiveBoard((await r5.json()).stocks);
      setLastUpdate(new Date().toLocaleTimeString('zh-CN'));
    } catch { /* ignore */ }
    finally    { setLoading(false); }
  }, []);

  useEffect(() => {
    fetchAll();
    if (!autoRefresh) return;
    const t = setInterval(fetchAll, 3000);
    return () => clearInterval(t);
  }, [fetchAll, autoRefresh]);

  return { yesterdayFirst, yesterdayConsec, touchedToday, oneWordBoard, consecutiveBoard, loading, lastUpdate };
}

// ── 导出主组件 ────────────────────────────────────────────────────────
export default function MarketTables() {
  const {
    yesterdayFirst, yesterdayConsec, touchedToday, oneWordBoard, consecutiveBoard, loading, lastUpdate,
  } = useMarketData();

  return (
    <div>
      <div style={{ fontSize: 12, color: '#aaa', marginBottom: 14 }}>
        页面本地时间：{lastUpdate || '—'}（每3秒自动刷新；回放当前时间见顶部模式栏）
      </div>

      {/* ③ 开盘涨停（一字板）*/}
      <StockTable
        title="③ 开盘涨停（一字板）"
        rows={oneWordBoard}
        cols={COLS_ONE_WORD}
        loading={loading}
        note="open = 涨停价，按封单金额排序"
      />

      {/* ④ 今日连板成功 */}
      <StockTable
        title="④ 今日连板成功"
        rows={consecutiveBoard}
        cols={COLS_CONSECUTIVE}
        loading={loading}
        note="昨日涨停 + 今日触板，高连板排前"
      />

      {/* ① 昨日首板今日表现 */}
      <StockTable
        title="① 昨日首板 — 今日表现"
        rows={yesterdayFirst}
        cols={COLS_YESTERDAY}
        loading={loading}
        note="昨日首次涨停（limit_times=1）"
      />

      {/* ② 昨日连板今日表现 */}
      <StockTable
        title="② 昨日连板 — 今日表现"
        rows={yesterdayConsec}
        cols={COLS_YESTERDAY}
        loading={loading}
        note="昨日连板≥2板，高板数排前"
      />

      {/* ⑤ 今日触板 */}
      <StockTable
        title="⑤ 今日触板（按涨幅）"
        rows={touchedToday}
        cols={COLS_TOUCHED}
        loading={loading}
        note="9:30后 high ≥ 涨停价"
      />
    </div>
  );
}
