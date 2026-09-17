'use client';

import { useEffect, useMemo, useState } from 'react';
import { useRouter } from 'next/navigation';
import { getToken } from '@/lib/authClient';
import { useBoardPanels } from '@/lib/useBoardPanels';
import type { BoardRow } from '@/lib/boardTypes';
import BoardTable, { type ContentField } from '@/components/board/BoardTable';
import BoardToolbar from '@/components/board/BoardToolbar';
import GroupHeaderBar from '@/components/board/GroupHeaderBar';
import BoardDetailDrawer from '@/components/board/BoardDetailDrawer';

const today = () => {
  const d = new Date();
  return `${d.getFullYear()}${String(d.getMonth() + 1).padStart(2, '0')}${String(d.getDate()).padStart(2, '0')}`;
};

const groupKey = (id: string, name: string) => {
  const value = `${id} ${name}`.toLowerCase();
  if (value.includes('首板') || value.includes('first')) return 'first';
  if (value.includes('连板') || value.includes('consecutive')) return 'consecutive';
  if (value.includes('容量') || value.includes('capacity')) return 'capacity';
  if (value.includes('资讯') || value.includes('news')) return 'news';
  return id;
};

export default function BoardPage() {
  const router = useRouter();
  const [ready, setReady] = useState(false);
  const [date, setDate] = useState(today);
  const [enabledGroups, setEnabledGroups] = useState<Record<string, boolean>>({ first: true, consecutive: true, capacity: true, news: true });
  const [hideHidden, setHideHidden] = useState(true);
  const [inlineChart, setInlineChart] = useState(false);
  const [selected, setSelected] = useState<{ row: BoardRow; contentField: ContentField } | null>(null);
  const { data, loading, error } = useBoardPanels(date, ready);

  useEffect(() => {
    if (!getToken()) router.replace('/login');
    else setReady(true);
  }, [router]);
  useEffect(() => { setSelected(null); }, [date]);

  const groups = useMemo(() => data?.groups || [], [data]);
  const toggle = (id: string) => setEnabledGroups((old) => ({ ...old, [id]: old[id] === false }));

  return <main className="min-h-screen bg-slate-100 text-slate-900">
    <div className="mx-auto max-w-[1800px]">
      <header className="flex flex-wrap items-center justify-between gap-3 bg-white px-4 py-3">
        <div><h1 className="m-0 text-lg font-semibold">策略分组监控看板</h1><p className="m-0 text-[12px] text-slate-500">{data?.date || date} · {data?.session || '交易时段'} · 市场时间 {data?.market_time || '-'}</p></div>
        <div className="text-[12px] text-slate-500">{loading ? '正在更新' : error ? '更新失败，显示上一份数据' : '数据正常'}</div>
      </header>
      <BoardToolbar date={date} onDateChange={setDate} enabledGroups={enabledGroups} onToggleGroup={toggle} hideHidden={hideHidden} onHideHidden={setHideHidden} inlineChart={inlineChart} onInlineChart={setInlineChart} loading={loading} />
      {error && <div className="border-b border-amber-200 bg-amber-50 px-3 py-2 text-[12px] text-amber-800">{error}</div>}
      {!ready ? <div className="p-8 text-center text-slate-400">验证登录状态…</div> : groups.filter((group) => enabledGroups[groupKey(group.id, group.name)] !== false).map((group) => <section key={group.id} className="mx-4 mb-5 bg-white">
        <GroupHeaderBar group={group} />
        {group.tables.map((table) => { const field: ContentField = group.id === 'news' ? 'news' : 'reason'; return <div key={table.id} className="mt-4 shadow-sm"><div className="flex flex-wrap items-center gap-x-2 rounded-t-lg border border-b-0 border-slate-200 bg-white px-3 py-2 text-[12px] text-slate-500"><span className="text-[14px] font-medium text-slate-700">{table.name}</span><span className="rounded bg-slate-100 px-1.5 py-0.5">{table.count} 只 · 封板率 {table.seal_rate == null ? '-' : `${table.seal_rate}%`}</span></div><BoardTable table={table} contentField={field} hideHidden={hideHidden} onSelect={(row, contentField) => setSelected({ row, contentField })} />{inlineChart && selected && selected.row.row_id && selected.row.row_id === table.rows.find((r) => r.row_id === selected.row.row_id)?.row_id && <BoardDetailDrawer row={selected.row} tradeDate={data?.date || date} contentField={selected.contentField} inline onClose={() => setSelected(null)} />}</div>; })}
      </section>)}
      {!loading && ready && groups.length === 0 && <div className="p-8 text-center text-slate-400">暂无看板数据</div>}
      {selected && !inlineChart && <BoardDetailDrawer row={selected.row} tradeDate={data?.date || date} contentField={selected.contentField} onClose={() => setSelected(null)} />}
    </div>
  </main>;
}
