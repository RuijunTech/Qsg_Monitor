'use client';

import { useEffect, useMemo, useState } from 'react';
import {
  useReactTable,
  getCoreRowModel,
  getSortedRowModel,
  flexRender,
  createColumnHelper,
  type SortingState,
  type VisibilityState,
} from '@tanstack/react-table';
import { authFetch } from '@/lib/authClient';
import StockChart from './StockChart';

// ── 类型（与后端 /market/stocks 返回一致）────────────────────────────
export interface StockRow {
  ts_code: string;
  code: string;
  name: string;
  has_tick: boolean;
  price: number;
  pct_chg: number;
  upper_limit: number;
  prev_close: number;
  open: number;
  high: number;
  low: number;
  bid_p1: number;
  bid_v1: number;
  ask_p1: number;
  ask_v1: number;
  seal_state: string;
  seal_amount: number;      // 万元
  first_touch_time: string;
  first_seal_time: string;
  is_touched: boolean;
  is_sealed: boolean;
  is_one_word: boolean;
  /** 最近实际交易日是否涨停：1=连板候选，0=首板候选，null=未知 */
  is_limit_up: number | null;
  prev_close_hist: number;
  stage: string;
  auction_status: boolean;
  // #49 集合竞价挂单强弱
  pending_vol_spread: number | null;  // 挂单量差（股）
  pending_amt_spread: number | null;  // 挂单金额差（万元）
  topics: string[];
  news: string;
}

// ── 工具 ─────────────────────────────────────────────────────────────
const pctColor = (v: number) => (v > 0 ? '#c0392b' : v < 0 ? '#27ae60' : '#777');
const pctStr = (v: number | null | undefined) => {
  if (v == null) return '-';
  return (v > 0 ? '+' : '') + v.toFixed(2) + '%';
};
const fmtAmt = (v?: number) => {
  if (!v) return '-';
  if (v >= 10000) return (v / 10000).toFixed(2) + '亿';
  if (v >= 1) return v.toFixed(0) + '万';
  return v.toFixed(1) + '万';
};
const fmtVol = (v?: number) => {
  if (!v) return '-';
  if (v >= 100000000) return (v / 100000000).toFixed(2) + '亿';
  if (v >= 10000) return (v / 10000).toFixed(1) + '万';
  return String(v);
};
const shortTime = (t?: string) => (t ? t.slice(0, 5) : '-');

// ── 单元格 ───────────────────────────────────────────────────────────
const PctCell = ({ v }: { v: number }) => (
  <span className="font-mono font-semibold tabular-nums" style={{ color: pctColor(v) }}>
    {pctStr(v)}
  </span>
);

const sealColor = (s: string) =>
  s.includes('首封') ? '#c0392b'
    : s.includes('炸板') ? '#e67e22'
    : s.includes('回封') ? '#8e44ad'
    : s.includes('触板') ? '#f39c12'
    : '#999';

const SealTag = ({ s }: { s?: string }) => {
  if (!s) return <span className="text-gray-300">-</span>;
  return (
    <span
      className="inline-block rounded px-1.5 py-0.5 text-[11px] font-medium whitespace-nowrap"
      style={{ background: sealColor(s) + '18', color: sealColor(s) }}
    >
      {s}
    </span>
  );
};

const TopicsCell = ({ topics }: { topics?: string[] }) => {
  if (!topics?.length) return <span className="text-gray-300">-</span>;
  return (
    <span className="flex flex-wrap gap-0.5">
      {topics.slice(0, 2).map((t, i) => (
        <span
          key={i}
          className="inline-block rounded bg-blue-50 px-1 py-0.5 text-[11px] text-blue-700 whitespace-nowrap"
        >
          {t}
        </span>
      ))}
      {topics.length > 2 && <span className="text-[11px] text-gray-400">+{topics.length - 2}</span>}
    </span>
  );
};

const NewsCell = ({ news }: { news?: string }) =>
  news ? (
    <span className="block max-w-[220px] truncate text-[12px] text-gray-600" title={news}>
      {news}
    </span>
  ) : (
    <span className="text-gray-300">-</span>
  );

const StageTag = ({ stage }: { stage?: string }) => {
  if (!stage) return <span className="text-gray-300">-</span>;
  const color = stage === '连板' ? '#c0392b' : stage === '首板' ? '#e67e22' : '#b5895a';
  return (
    <span
      className="inline-block rounded px-1.5 py-0.5 text-[11px] font-bold text-white whitespace-nowrap"
      style={{ background: color }}
    >
      {stage}
    </span>
  );
};

const TimeCell = ({ t }: { t?: string }) => (
  <span className="font-mono text-[12px] text-gray-600 tabular-nums">{shortTime(t)}</span>
);

const AuctionTag = ({ on }: { on: boolean }) =>
  on ? (
    <span className="inline-block rounded bg-orange-100 px-1.5 py-0.5 text-[11px] font-bold text-orange-600">竞价涨停</span>
  ) : (
    <span className="text-gray-300">-</span>
  );

// ── 列定义 ───────────────────────────────────────────────────────────
const ch = createColumnHelper<StockRow>();

const COLUMNS = [
  ch.accessor('code', {
    id: 'code',
    header: '代码',
    cell: (i) => <span className="font-mono text-[13px] font-bold">{i.getValue()}</span>,
  }),
  ch.accessor('name', {
    id: 'name',
    header: '名称',
    cell: (i) => <span className="text-[13px] text-gray-800">{i.getValue()}</span>,
  }),
  ch.accessor('price', {
    header: '现价',
    cell: (i) => {
      const val = i.getValue();
      return <span className="font-mono tabular-nums">{val ? val.toFixed(2) : '-'}</span>;
    },
  }),
  ch.accessor('pct_chg', {
    header: '涨幅',
    cell: (i) => <PctCell v={i.getValue()} />,
  }),
  ch.accessor('upper_limit', {
    header: '涨停价',
    cell: (i) => {
      const val = i.getValue();
      return <span className="font-mono text-[12px] text-gray-500 tabular-nums">{val ? val.toFixed(2) : '-'}</span>;
    },
  }),
  ch.accessor('prev_close', {
    header: '昨收',
    cell: (i) => {
      const val = i.getValue();
      return <span className="font-mono text-[12px] text-gray-500 tabular-nums">{val ? val.toFixed(2) : '-'}</span>;
    },
  }),
  ch.accessor('seal_state', {
    header: '封板状态',
    cell: (i) => <SealTag s={i.getValue()} />,
  }),
  ch.accessor('seal_amount', {
    header: '封单/挂单差',
    cell: (i) => {
      const row = i.row.original;
      // 集合竞价时显示挂单金额差
      if (row.auction_status && row.pending_amt_spread !== null) {
        const val = row.pending_amt_spread;
        const color = val > 0 ? 'text-red-600' : val < 0 ? 'text-green-600' : 'text-gray-600';
        return <span className={`font-mono text-[12px] font-semibold ${color} tabular-nums`}>{fmtAmt(val)}</span>;
      }
      // 连续竞价时显示封单金额
      return <span className="font-mono text-[12px] font-semibold text-red-600 tabular-nums">{fmtAmt(i.getValue())}</span>;
    },
  }),
  ch.accessor('bid_p1', {
    header: '买一价',
    cell: (i) => <span className="font-mono text-[12px] text-gray-600 tabular-nums">{i.getValue() ? i.getValue().toFixed(2) : '-'}</span>,
  }),
  ch.accessor('bid_v1', {
    header: '买一量',
    cell: (i) => <span className="font-mono text-[12px] text-gray-600 tabular-nums">{fmtVol(i.getValue())}</span>,
  }),
  ch.accessor('stage', {
    header: '连板',
    cell: (i) => <StageTag stage={i.getValue()} />,
  }),
  ch.accessor('first_touch_time', {
    header: '首触',
    cell: (i) => <TimeCell t={i.getValue()} />,
  }),
  ch.accessor('first_seal_time', {
    header: '首封',
    cell: (i) => <TimeCell t={i.getValue()} />,
  }),
  ch.accessor('auction_status', {
    header: '竞价',
    cell: (i) => <AuctionTag on={i.getValue()} />,
  }),
  ch.accessor('pending_vol_spread', {
    id: 'auction_strength',
    header: '竞价强弱',
    cell: (i) => {
      const row = i.row.original;
      if (!row.auction_status) return <span className="text-gray-400 text-[11px]">-</span>;
      
      const volSpread = row.pending_vol_spread || 0;
      const amtSpread = row.pending_amt_spread || 0;
      
      return (
        <div style={{ fontSize: 11, textAlign: 'right', lineHeight: 1.3 }}>
          <div style={{ color: volSpread > 0 ? '#c0392b' : volSpread < 0 ? '#27ae60' : '#999' }}>
            量: {(volSpread / 100).toFixed(0)}手
          </div>
          <div style={{ color: amtSpread > 0 ? '#c0392b' : amtSpread < 0 ? '#27ae60' : '#999' }}>
            额: {amtSpread.toFixed(0)}万
          </div>
        </div>
      );
    },
    enableSorting: true,
  }),
  ch.accessor('topics', {
    header: '题材',
    cell: (i) => <TopicsCell topics={i.getValue()} />,
  }),
  ch.accessor('news', {
    header: '新闻事件',
    cell: (i) => <NewsCell news={i.getValue()} />,
  }),
];

// ── 筛选分类 ─────────────────────────────────────────────────────────
type FilterKey = 'all' | 'sealed' | 'oneword' | 'consecutive' | 'touched' | 'zhaban' | 'auction';

const FILTERS: { key: FilterKey; label: string }[] = [
  { key: 'all', label: '全部' },
  { key: 'sealed', label: '封板' },
  { key: 'oneword', label: '一字板' },
  { key: 'consecutive', label: '连板' },
  { key: 'touched', label: '触板' },
  { key: 'zhaban', label: '炸板' },
  { key: 'auction', label: '竞价涨停' },
];

function matchFilter(row: StockRow, f: FilterKey): boolean {
  switch (f) {
    case 'sealed': return row.is_sealed;
    case 'oneword': return row.is_one_word;
    case 'consecutive': return row.is_limit_up === 1;
    case 'touched': return row.is_touched;
    case 'zhaban': return row.seal_state?.includes('炸板') || false;
    case 'auction': return row.auction_status;
    default: return true;
  }
}

// ── 密度（行距/列距）────────────────────────────────────────────────
type Density = 'compact' | 'normal' | 'relaxed';

const CELL_PAD: Record<Density, string> = {
  compact: 'px-1.5 py-0.5',
  normal: 'px-3 py-2',
  relaxed: 'px-4 py-3',
};

const DENSITY_OPTIONS: { key: Density; label: string }[] = [
  { key: 'compact', label: '紧凑' },
  { key: 'normal', label: '默认' },
  { key: 'relaxed', label: '宽松' },
];

// ── 数据 hook ────────────────────────────────────────────────────────
function useMarketStocks() {
  const [stocks, setStocks] = useState<StockRow[]>([]);
  const [loading, setLoading] = useState(true);
  const [lastUpdate, setLastUpdate] = useState('');

  useEffect(() => {
    let alive = true;
    async function fetchAll() {
      try {
        const resp = await authFetch('/market/stocks');
        if (!resp.ok) return;
        const data = await resp.json();
        if (alive) {
          setStocks(data.stocks ?? []);
          setLastUpdate(new Date().toLocaleTimeString('zh-CN'));
        }
      } catch { /* ignore */ }
      finally { if (alive) setLoading(false); }
    }
    fetchAll();
    const t = setInterval(fetchAll, 3000);
    return () => { alive = false; clearInterval(t); };
  }, []);

  return { stocks, loading, lastUpdate };
}

// ── 详情抽屉（点行展开，走势图占位 #34）─────────────────────────────
function StockDetail({ row, onClose }: { row: StockRow | null; onClose: () => void }) {
  if (!row) return null;
  const kv: [string, React.ReactNode][] = [
    ['代码', <span key="c" className="font-mono">{row.ts_code}</span>],
    ['现价', <span key="p" className="font-mono">{row.price ? row.price.toFixed(2) : '-'}</span>],
    ['涨幅', <PctCell v={row.pct_chg} />],
    ['涨停价', <span key="u" className="font-mono">{row.upper_limit ? row.upper_limit.toFixed(2) : '-'}</span>],
    ['昨收', <span key="pc" className="font-mono">{row.prev_close ? row.prev_close.toFixed(2) : '-'}</span>],
    ['今开', <span key="o" className="font-mono">{row.open ? row.open.toFixed(2) : '-'}</span>],
    ['最高', <span key="h" className="font-mono">{row.high ? row.high.toFixed(2) : '-'}</span>],
    ['最低', <span key="l" className="font-mono">{row.low ? row.low.toFixed(2) : '-'}</span>],
    ['封板状态', <SealTag s={row.seal_state} />],
    ['封单金额', <span key="sa" className="font-mono text-red-600">{fmtAmt(row.seal_amount)}</span>],
    ['买一', <span key="b1" className="font-mono">{row.bid_p1 ? row.bid_p1.toFixed(2) : '-'} × {fmtVol(row.bid_v1)}</span>],
    ['卖一', <span key="a1" className="font-mono">{row.ask_p1 ? row.ask_p1.toFixed(2) : '-'} × {fmtVol(row.ask_v1)}</span>],
    ['连板阶段', <StageTag stage={row.stage} />],
    ['首触时间', <TimeCell t={row.first_touch_time} />],
    ['首封时间', <TimeCell t={row.first_seal_time} />],
    ['竞价涨停', <AuctionTag on={row.auction_status} />],
    ['题材', <TopicsCell topics={row.topics} />],
    ['新闻', <span key="n" className="text-[12px] text-gray-600">{row.news || '-'}</span>],
  ];
  return (
    <div className="fixed inset-y-0 right-0 z-50 flex w-[380px] flex-col border-l border-gray-200 bg-white shadow-xl">
      <div className="flex items-center justify-between border-b border-gray-100 px-4 py-3">
        <div className="flex items-center gap-2">
          <span className="font-mono font-bold">{row.code}</span>
          <span className="text-gray-700">{row.name}</span>
        </div>
        <button onClick={onClose} className="text-gray-400 hover:text-gray-600">✕</button>
      </div>
      {/* 走势图（#34 分钟 K 线） */}
      <div className="border-b border-gray-100 bg-white p-4">
        <StockChart code={row.code} tradeDate="20260911" height={280} />
      </div>
      <div className="flex-1 overflow-y-auto p-4">
        <dl className="space-y-2">
          {kv.map(([k, v]) => (
            <div key={k} className="flex items-center justify-between text-[13px]">
              <dt className="text-gray-500">{k}</dt>
              <dd className="text-right">{v}</dd>
            </div>
          ))}
        </dl>
      </div>
    </div>
  );
}

// ── 主组件 ───────────────────────────────────────────────────────────
export default function MarketTables() {
  const { stocks: realtimeStocks, loading, lastUpdate } = useMarketStocks();
  
  // 使用静态快照或实时数据
  const stocks = realtimeStocks;
  
  const [filter, setFilter] = useState<FilterKey>('all');
  const [sorting, setSorting] = useState<SortingState>([]);
  const [density, setDensity] = useState<Density>('normal');
  const [columnVisibility, setColumnVisibility] = useState<VisibilityState>({
    bid_p1: false,
    bid_v1: false,
    auction_status: false,
  });
  const [selected, setSelected] = useState<StockRow | null>(null);

  const filtered = useMemo(
    () => stocks.filter((r) => matchFilter(r, filter)),
    [stocks, filter]
  );

  const table = useReactTable({
    data: filtered,
    columns: COLUMNS,
    state: { sorting, columnVisibility },
    onSortingChange: setSorting,
    onColumnVisibilityChange: setColumnVisibility,
    getCoreRowModel: getCoreRowModel(),
    getSortedRowModel: getSortedRowModel(),
  });

  const pad = CELL_PAD[density];

  return (
    <div>
      {/* 工具栏 */}
      <div className="mb-3 flex flex-wrap items-center gap-2">
        <span className="text-[12px] text-gray-400">
          页面本地时间 {lastUpdate || '—'} · {filtered.length} 只（每3秒刷新）
        </span>
        <span className="mx-1 h-4 w-px bg-gray-200" />
        {FILTERS.map((f) => (
          <button
            key={f.key}
            onClick={() => setFilter(f.key)}
            className={
              'rounded px-2.5 py-1 text-[12px] transition ' +
              (filter === f.key ? 'bg-blue-600 text-white' : 'bg-gray-100 text-gray-600 hover:bg-gray-200')
            }
          >
            {f.label}
          </button>
        ))}
        <span className="mx-1 h-4 w-px bg-gray-200" />
        {/* 密度调节 */}
        <div className="flex items-center overflow-hidden rounded border border-gray-200">
          {DENSITY_OPTIONS.map((d) => (
            <button
              key={d.key}
              onClick={() => setDensity(d.key)}
              className={
                'px-2.5 py-1 text-[12px] transition ' +
                (density === d.key ? 'bg-gray-700 text-white' : 'bg-white text-gray-600 hover:bg-gray-100')
              }
            >
              {d.label}
            </button>
          ))}
        </div>
        <span className="mx-1 h-4 w-px bg-gray-200" />
        {/* 列设置 */}
        <details className="relative">
          <summary className="cursor-pointer rounded bg-gray-100 px-2.5 py-1 text-[12px] text-gray-600 hover:bg-gray-200">
            列设置 ⚙
          </summary>
          <div className="absolute left-0 top-full z-30 mt-1 w-44 rounded border border-gray-200 bg-white p-2 shadow-lg">
            {table.getAllLeafColumns().map((col) => (
              <label key={col.id} className="flex items-center gap-2 py-1 text-[12px]">
                <input
                  type="checkbox"
                  checked={col.getIsVisible()}
                  onChange={col.getToggleVisibilityHandler()}
                  disabled={col.id === 'code'}
                />
                {typeof col.columnDef.header === 'string' ? col.columnDef.header : col.id}
              </label>
            ))}
          </div>
        </details>
      </div>

      {/* 表格 */}
      <div className="overflow-auto rounded border border-gray-300" style={{ maxHeight: 'calc(100vh - 180px)' }}>
        <table className="w-full border-collapse text-[13px]">
          <thead className="sticky top-0 z-20">
            {table.getHeaderGroups().map((hg) => (
              <tr key={hg.id} className="bg-gray-100">
                {hg.headers.map((header) => (
                  <th
                    key={header.id}
                    onClick={header.column.getToggleSortingHandler()}
                    className={
                      'cursor-pointer select-none whitespace-nowrap border-b-2 border-r border-gray-200 px-3 py-2 text-left font-semibold text-gray-600 last:border-r-0 ' +
                      (header.column.id === 'code' ? 'sticky left-0 z-10 bg-gray-100' : '')
                    }
                  >
                    <span className="inline-flex items-center gap-0.5">
                      {flexRender(header.column.columnDef.header, header.getContext())}
                      {header.column.getIsSorted()
                        ? (header.column.getIsSorted() === 'asc' ? ' ↑' : ' ↓')
                        : ''}
                    </span>
                  </th>
                ))}
              </tr>
            ))}
          </thead>
          <tbody>
            {loading && filtered.length === 0 ? (
              <tr><td colSpan={COLUMNS.length} className="border-b border-gray-100 px-3 py-6 text-center text-gray-400">加载中…</td></tr>
            ) : filtered.length === 0 ? (
              <tr><td colSpan={COLUMNS.length} className="border-b border-gray-100 px-3 py-6 text-center text-gray-400">暂无数据（非交易时段或尚未发生）</td></tr>
            ) : (
              table.getRowModel().rows.map((row) => (
                <tr
                  key={row.id}
                  onClick={() => setSelected(row.original)}
                  className={
                    'cursor-pointer transition hover:bg-blue-50 ' +
                    (row.index % 2 === 0 ? 'bg-white' : 'bg-gray-50/50')
                  }
                >
                  {row.getVisibleCells().map((cell) => (
                    <td
                      key={cell.id}
                      className={
                        'whitespace-nowrap border-b border-r border-gray-100 last:border-r-0 ' + pad + ' ' +
                        (cell.column.id === 'code' ? 'sticky left-0 z-10 bg-inherit' : '')
                      }
                    >
                      {flexRender(cell.column.columnDef.cell, cell.getContext())}
                    </td>
                  ))}
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      {/* 详情抽屉 */}
      {selected && <StockDetail row={selected} onClose={() => setSelected(null)} />}
    </div>
  );
}
