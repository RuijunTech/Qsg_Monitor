'use client';

import { useMemo, useState } from 'react';
import type { BoardRow, BoardTableData } from '@/lib/boardTypes';
import { fmt, fmtProb, pctColor } from './theme';

export type ContentField = 'reason' | 'news';

// 可排序列：#1 时间 + 全部数值列（代码/名称/概念/文本列不参与）。
type SortKey =
  | 'time'
  | 'price'
  | 'pct_chg'
  | 'auction_pct'
  | 'auction_amount'
  | 'amount'
  | 'float_mv'
  | 'score'
  | 'seal_prob';

const SORTABLE = new Set<SortKey>([
  'time', 'price', 'pct_chg', 'auction_pct', 'auction_amount',
  'amount', 'float_mv', 'score', 'seal_prob',
]);

interface Props {
  table: BoardTableData;
  contentField?: ContentField;
  hideHidden?: boolean;
  onSelect?: (row: BoardRow, contentField: ContentField) => void;
}

const amount = (value: number | null) => {
  if (value == null) return '-';
  if (Math.abs(value) >= 100000000) return `${(value / 100000000).toFixed(2)}亿`;
  if (Math.abs(value) >= 10000) return `${(value / 10000).toFixed(1)}万`;
  return value.toFixed(0);
};

export default function BoardTable({ table, contentField = 'reason', hideHidden = true, onSelect }: Props) {
  const [sort, setSort] = useState<SortKey>('time');
  const [asc, setAsc] = useState(false); // false = 降序（默认）
  const rows = useMemo(() => {
    const visible = hideHidden ? table.rows.filter((row) => !row.hidden) : table.rows;
    const dir = asc ? 1 : -1;
    return [...visible].sort((a, b) => {
      // 空值（含时间空串）无论升/降一律排最后。
      if (sort === 'time') {
        const av = a.time || '';
        const bv = b.time || '';
        if (!av || !bv) return !av && !bv ? 0 : !av ? 1 : -1;
        return av < bv ? -dir : av > bv ? dir : 0;
      }
      const av = a[sort];
      const bv = b[sort];
      if (av == null || bv == null) return av == null && bv == null ? 0 : av == null ? 1 : -1;
      return av < bv ? -dir : av > bv ? dir : 0;
    });
  }, [hideHidden, sort, asc, table.rows]);
  const contentHeader = contentField === 'news' ? '新闻事件' : '异动原因';
  // 展示顺序：身份（时间/代码/名称）→ 价 → 量 → 策略分 → 文本参考列（概念/原因放最右）。
  // 与 columns.py / 契约 §2 的「口径编号」顺序（稳定 #1..#13）不同：那份是取数口径清单，本数组只决定渲染顺序。
  const headers: [string, string][] = [
    ['time', '时间'], ['code', '代码'], ['name', '名称'],
    ['price', '最新价'], ['pct_chg', '涨幅'], ['auction_pct', '竞价涨幅'], ['auction_amount', '竞价金额'],
    ['amount', '金额'], ['float_mv', '流值'], ['score', '得分'], ['seal_prob', '封板概率'],
    ['topics', '概念'], ['content', contentHeader],
  ];
  return (
    // 纵向封顶 8 行：行高 ≈ 34.7px（td py-2 + 12px 文本行高），表头 34px。
    // 容器高 317px(19.8125rem) ≈ 8 行 + 表头 + 边框/横向滚动条余量；行高/字号变化时同步调整。
    // 超出即出垂直滚动条（表头 sticky 留在顶部）
    <div className="max-h-[19.8125rem] overflow-auto rounded-b-lg border border-slate-200 bg-white">
      <table className="min-w-[1180px] w-full border-collapse text-[12px]">
        <thead className="sticky top-0 z-10 bg-slate-50 text-left text-slate-600">
          <tr>{headers.map(([key, label]) => {
            const sortable = SORTABLE.has(key as SortKey);
            return <th key={key} className={`whitespace-nowrap border-b border-slate-200 px-2 py-2 font-semibold ${sortable ? 'cursor-pointer select-none' : ''} ${key === 'time' || key === 'code' ? 'sticky z-10 bg-slate-50' : ''} ${key === 'time' ? 'left-0' : key === 'code' ? 'left-[68px]' : ''}`} onClick={() => { if (!sortable) return; if (sort === key) { setAsc((v) => !v); } else { setSort(key as SortKey); setAsc(false); } }}>{label}{sort === key ? (asc ? ' ↑' : ' ↓') : ''}</th>;
          })}</tr>
        </thead>
        <tbody>
          {rows.length === 0 ? <tr><td colSpan={headers.length} className="px-3 py-6 text-center text-slate-400">暂无数据</td></tr> : rows.map((row, index) => {
            const content = contentField === 'news' ? row.news : row.reason;
            return <tr key={row.row_id} onClick={() => onSelect?.(row, contentField)} className={`cursor-pointer border-b border-slate-100 hover:bg-blue-50 ${index % 2 ? 'bg-slate-50/50' : 'bg-white'}`}>
              <td className="sticky left-0 z-[1] whitespace-nowrap bg-inherit px-2 py-2 font-mono text-slate-500">{row.time?.slice(0, 8) || '-'}</td>
              <td className="sticky left-[68px] z-[1] bg-inherit px-2 py-2 font-mono font-semibold text-slate-700">{row.code || '-'}</td>
              <td className="whitespace-nowrap px-2 py-2 text-slate-800">{row.name || '-'}</td>
              <td className="px-2 py-2 font-mono">{fmt(row.price)}</td>
              <td className="px-2 py-2 font-mono font-semibold" style={{ color: pctColor(row.pct_chg) }}>{fmt(row.pct_chg, '%')}</td>
              <td className="px-2 py-2 font-mono" style={{ color: pctColor(row.auction_pct) }}>{fmt(row.auction_pct, '%')}</td>
              <td className="px-2 py-2 font-mono">{amount(row.auction_amount)}</td>
              <td className="px-2 py-2 font-mono">{amount(row.amount)}</td>
              <td className="px-2 py-2 font-mono">{amount(row.float_mv)}</td>
              <td className="px-2 py-2 font-mono">{fmt(row.score)}</td>
              <td className="px-2 py-2 font-mono">{fmtProb(row.seal_prob)}</td>
              <td className="max-w-[130px] truncate px-2 py-2 text-slate-600" title={row.topics?.join(' / ') || ''}>{row.topics?.join(' / ') || '-'}</td>
              <td className="max-w-[230px] truncate px-2 py-2 text-slate-600" title={content || ''}>{content || '-'}</td>
            </tr>;
          })}
        </tbody>
      </table>
    </div>
  );
}
