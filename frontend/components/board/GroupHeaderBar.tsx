import type { BoardGroup } from '@/lib/boardTypes';
import { BOARD_GROUP_COLORS, fmt, pctColor } from './theme';

export default function GroupHeaderBar({ group }: { group: BoardGroup }) {
  const m = group.metrics;
  // 四价顺序按标签「高开低收」逐字对应（高 / 开 / 低 / 收）
  const fourPrices: Array<[string, number | null | undefined]> = [
    ['高', m?.high_pct],
    ['开', m?.open_pct],
    ['低', m?.low_pct],
    ['收', m?.close_pct],
  ];
  return <div className="flex flex-wrap items-center gap-x-5 gap-y-1 border-y border-slate-200 bg-slate-50 px-3 py-2" style={{ borderLeft: `4px solid ${BOARD_GROUP_COLORS[group.id] || '#64748b'}` }}>
    <div className="font-semibold text-slate-800">{group.name} <span className="ml-1 text-[11px] font-normal text-slate-500">{group.subtitle}</span></div>
    <span className="text-slate-500">高开低收
      {fourPrices.map(([label, value]) => <b key={label} title={label} className="ml-1.5 font-normal" style={{ color: pctColor(value) }}>{fmt(value, '%')}</b>)}
    </span>
    <span className="text-slate-500">情绪 <b className="text-slate-700">{m?.emotion || '-'}</b></span>
    <span className="text-slate-500">状态 <b className="text-slate-700">{m?.status || '-'}</b></span>
    <span className="text-slate-500">仓位 <b className="text-slate-700">{m?.position || '-'}</b></span>
  </div>;
}
