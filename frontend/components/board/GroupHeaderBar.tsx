import type { BoardGroup } from '@/lib/boardTypes';
import { BOARD_GROUP_COLORS, fmt, pctColor } from './theme';

export default function GroupHeaderBar({ group }: { group: BoardGroup }) {
  const m = group.metrics;
  // 四价顺序为「开高低收」，逐项自带标签，只看数字也不会认错
  const fourPrices: Array<[string, number | null | undefined]> = [
    ['开', m?.open_pct],
    ['高', m?.high_pct],
    ['低', m?.low_pct],
    ['收', m?.close_pct],
  ];
  return <div className="flex flex-wrap items-center gap-x-5 gap-y-1 border-y border-slate-200 bg-slate-50 px-3 py-2" style={{ borderLeft: `4px solid ${BOARD_GROUP_COLORS[group.id] || '#64748b'}` }}>
    <div className="font-semibold text-slate-800">{group.name}</div>
    <span className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded bg-slate-200/70 px-2 py-0.5">
      {fourPrices.map(([label, value]) => <span key={label}><span className="text-[11px] text-slate-500">{label}:</span><b className="ml-0.5 font-normal" style={{ color: pctColor(value) }}>{fmt(value, '%')}</b></span>)}
    </span>
    <span className="text-slate-500">情绪 <b className="text-slate-700">{m?.emotion || '-'}</b></span>
    <span className="text-slate-500">状态 <b className="text-slate-700">{m?.status || '-'}</b></span>
    <span className="text-slate-500">仓位 <b className="text-slate-700">{m?.position || '-'}</b></span>
  </div>;
}
