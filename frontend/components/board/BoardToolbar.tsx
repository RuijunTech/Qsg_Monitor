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

export default function BoardToolbar({ date, onDateChange, enabledGroups, onToggleGroup, hideHidden, onHideHidden, inlineChart, onInlineChart, loading }: Props) {
  return <div className="flex flex-wrap items-center gap-2 border-b border-slate-200 bg-white px-3 py-3 text-[12px]">
    <button className="border border-slate-300 px-2 py-1" aria-label="前一交易日" onClick={() => onDateChange(shiftDate(date, -1))}>←</button>
    <input type="date" value={`${date.slice(0, 4)}-${date.slice(4, 6)}-${date.slice(6, 8)}`} onChange={(e) => onDateChange(e.target.value.replaceAll('-', ''))} className="border border-slate-300 px-2 py-1" />
    <button className="border border-slate-300 px-2 py-1" aria-label="后一交易日" onClick={() => onDateChange(shiftDate(date, 1))}>→</button>
    <span className="mx-1 text-slate-400">{loading ? '加载中…' : '交易日'}</span>
    {['first', 'consecutive', 'capacity', 'news'].map((id) => <label key={id} className="flex items-center gap-1 whitespace-nowrap"><input type="checkbox" checked={enabledGroups[id] !== false} onChange={() => onToggleGroup(id)} />{id === 'first' ? '首板组' : id === 'consecutive' ? '连板组' : id === 'capacity' ? '容量组' : '资讯组'}</label>)}
    <label className="flex items-center gap-1 whitespace-nowrap"><input type="checkbox" checked={hideHidden} onChange={(e) => onHideHidden(e.target.checked)} />隐藏记录</label>
    <label className="flex items-center gap-1 whitespace-nowrap"><input type="checkbox" checked={inlineChart} onChange={(e) => onInlineChart(e.target.checked)} />K线可收起</label>
  </div>;
}
