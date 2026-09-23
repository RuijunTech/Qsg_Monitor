'use client';

interface Props {
  date: string;
  onDateChange: (date: string) => void;
  enabledGroups: Record<string, boolean>;
  onToggleGroup: (id: string) => void;
  hideHidden: boolean;
  onHideHidden: (value: boolean) => void;
  inlineChart: boolean;
  onInlineChart: (value: boolean) => void;
  loading?: boolean;
}

const shiftDate = (date: string, delta: number) => {
  const d = new Date(Date.UTC(Number(date.slice(0, 4)), Number(date.slice(4, 6)) - 1, Number(date.slice(6, 8))));
  d.setUTCDate(d.getUTCDate() + delta);
  return d.toISOString().slice(0, 10).replaceAll('-', '');
};

// 分组开关：id 与后端 groups[].id 对应，括号内副标题同 groups[].subtitle（panels.GROUP_LAYOUT）
const GROUPS: [string, string, string][] = [
  ['first', '首板组', '竞价+盘中'],
  ['consecutive', '连板组', '竞价+盘中'],
  ['capacity', '容量组', '翘板+容量'],
  ['news', '资讯组', '资讯+补充'],
];

export default function BoardToolbar({ date, onDateChange, enabledGroups, onToggleGroup, hideHidden, onHideHidden, inlineChart, onInlineChart, loading }: Props) {
  return <div className="flex flex-wrap items-center gap-2 border-b border-slate-200 bg-white px-4 pt-1 pb-3 text-[12px]">
    <span className="font-semibold whitespace-nowrap text-slate-700">显示分组：</span>
    {GROUPS.map(([id, name, subtitle]) => <label key={id} className="flex items-center gap-1 whitespace-nowrap"><input type="checkbox" checked={enabledGroups[id] !== false} onChange={() => onToggleGroup(id)} />{name}（{subtitle}）</label>)}
    <label className="flex items-center gap-1 whitespace-nowrap"><input type="checkbox" checked={hideHidden} onChange={(e) => onHideHidden(e.target.checked)} />隐藏记录</label>
    <label className="flex items-center gap-1 whitespace-nowrap"><input type="checkbox" checked={inlineChart} onChange={(e) => onInlineChart(e.target.checked)} />K线可收起</label>
    <div className="ml-auto flex items-center gap-2">
      <button className="border border-slate-300 px-2 py-1" aria-label="前一交易日" onClick={() => onDateChange(shiftDate(date, -1))}>←</button>
      <input type="date" value={`${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6, 8)}`} onChange={(e) => onDateChange(e.target.value.replaceAll('-', ''))} className="border border-slate-300 px-2 py-1" />
      <button className="border border-slate-300 px-2 py-1" aria-label="后一交易日" onClick={() => onDateChange(shiftDate(date, 1))}>→</button>
      <span className="mx-1 text-slate-400">{loading ? '加载中…' : ''}</span>
    </div>
  </div>;
}
