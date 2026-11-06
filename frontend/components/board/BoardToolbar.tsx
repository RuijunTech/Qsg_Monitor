'use client';

import Link from 'next/link';

interface Props {
  /** 后端返回的行情日期（YYYYMMDD）；只展示，不做切换。 */
  dataDate?: string | null;
  enabledGroups: Record<string, boolean>;
  onToggleGroup: (id: string) => void;
  /** 隐藏「已跌破 0.7」的行（仅前端过滤，不与空表相关）。 */
  hideFallen?: boolean;
  onToggleHideFallen?: () => void;
  loading?: boolean;
  /** 日终终值表命中标的数；>0 时显示入口。 */
  closeCount?: number;
  /** 仓位建议（market-timing base_position 均值，百分比）；null 时隐藏。 */
  positionPct?: number | null;
  /** 仓位徽标 tooltip（指数个数/均值/日期）。 */
  positionTitle?: string;
}

// 分组开关：id 与后端 groups[].id 对应，括号内副标题同 groups[].subtitle（panels.GROUP_LAYOUT）
const GROUPS: [string, string, string][] = [
  ['user_strategy', '用户策略组', '固定来源'],
  ['first', '首板组', '竞价+盘中'],
  ['consecutive', '连板组', '竞价+盘中'],
  ['capacity', '容量组', '翘板+容量'],
];

const fmtDate = (value?: string | null) =>
  value && /^\d{8}$/.test(value) ? `${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6, 8)}` : '-';

export default function BoardToolbar({ dataDate, enabledGroups, onToggleGroup, hideFallen = false, onToggleHideFallen, loading, closeCount, positionPct, positionTitle }: Props) {
  return <div className="flex flex-wrap items-center gap-2 border-b border-slate-200 bg-white px-4 pt-1 pb-2 text-[12px]">
    <span className="font-semibold whitespace-nowrap text-slate-700">显示分组：</span>
    {GROUPS.map(([id, name, subtitle]) => <label key={id} className="flex items-center gap-1 whitespace-nowrap"><input type="checkbox" checked={enabledGroups[id] !== false} onChange={() => onToggleGroup(id)} />{name}（{subtitle}）</label>)}
    <label className="ml-2 flex items-center gap-1 whitespace-nowrap border-l border-slate-200 pl-3" title="封板概率已跌破 70% 的已入板行不展示（仅前端过滤，库不删）"><input type="checkbox" checked={hideFallen === true} onChange={() => onToggleHideFallen?.()} />隐藏跌破行</label>
    {positionPct != null && (
      <span className="ml-1 flex items-center gap-1.5 whitespace-nowrap border-l border-slate-200 pl-3" title={positionTitle}>
        <span className="text-[12px] leading-4 text-slate-500">仓位</span>
        <span className="rounded-md bg-amber-100 px-2 py-0.5 font-mono text-[17px] leading-5 font-extrabold tabular-nums text-amber-600 ring-1 ring-amber-400/70">
          {Number(positionPct)}%
        </span>
      </span>
    )}
    <div className="ml-auto flex items-center gap-2">
      {closeCount ? (
        <Link
          href="/board/close"
          className="rounded border border-sky-600 px-2 py-0.5 font-semibold text-sky-700 hover:bg-sky-50"
          title="打开日终终值（model_score_close）页"
        >
          日终终值（{closeCount} 只）
        </Link>
      ) : null}
      <span className="text-slate-500">行情日期：<b className="font-mono font-normal text-slate-700">{fmtDate(dataDate)}</b></span>
      <span className="mx-1 text-slate-400">{loading ? '加载中…' : ''}</span>
    </div>
  </div>;
}
