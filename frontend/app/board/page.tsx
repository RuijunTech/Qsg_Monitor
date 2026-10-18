'use client';

import { useEffect, useMemo, useState } from 'react';
import { ensureFreshToken, redirectToLogin } from '@/lib/authClient';
import { useBoardPanels } from '@/lib/useBoardPanels';
import type { BoardRow } from '@/lib/boardTypes';
import BoardTable, { type ContentField } from '@/components/board/BoardTable';
import BoardToolbar from '@/components/board/BoardToolbar';
import GroupHeaderBar from '@/components/board/GroupHeaderBar';
import BoardDetailDrawer from '@/components/board/BoardDetailDrawer';

const groupKey = (id: string, name: string) => {
  const value = `${id} ${name}`.toLowerCase();
  if (value.includes('首板') || value.includes('first')) return 'first';
  if (value.includes('连板') || value.includes('consecutive')) return 'consecutive';
  if (value.includes('容量') || value.includes('capacity')) return 'capacity';
  if (value.includes('资讯') || value.includes('news')) return 'news';
  return id;
};

export default function BoardPage() {
  const [ready, setReady] = useState(false);
  const [enabledGroups, setEnabledGroups] = useState<Record<string, boolean>>({ first: true, consecutive: true, capacity: true });
  const [hideEmpty, setHideEmpty] = useState(true);
  const [selected, setSelected] = useState<{ row: BoardRow; contentField: ContentField } | null>(null);
  // 只读：不再传 ?date=，日期完全从后端响应取（data.date = 行情日期）
  const { data, loading, error } = useBoardPanels(ready);

  // 看板数据本身不鉴权（SSE 开放）；这里只静默续期登录态，续期失败才带 next 跳登录。
  useEffect(() => {
    let alive = true;
    void (async () => {
      const ok = await ensureFreshToken();
      if (!alive) return;
      if (ok) setReady(true);
      else redirectToLogin();
    })();
    return () => {
      alive = false;
    };
  }, []);
  useEffect(() => { setSelected(null); }, [data?.date]);

  const groups = useMemo(() => data?.groups || [], [data]);
  const toggle = (id: string) => setEnabledGroups((old) => ({ ...old, [id]: old[id] === false }));
  // 竖屏 2560 高：按内容自适应，空表隐藏后把高度让给满表；某组表全空则整组不渲染。
  const visibleGroups = useMemo(() => groups
    .filter((group) => { const key = groupKey(group.id, group.name); return key !== 'news' && enabledGroups[key] !== false; })
    .map((group) => ({ ...group, tables: hideEmpty ? group.tables.filter((table) => table.count > 0 || table.rows.length > 0) : group.tables }))
    .filter((group) => group.tables.length > 0), [groups, enabledGroups, hideEmpty]);

  return <main className="min-h-dvh bg-slate-100 text-slate-900">
    <div className="mx-auto max-w-[1800px]">
      <div className="mx-4">
        <header className="flex flex-wrap items-center justify-between gap-3 bg-white px-4 pt-3 pb-0">
          <h1 className="m-0 text-lg font-semibold">策略分组监控看板</h1>
        </header>
        <BoardToolbar dataDate={data?.date} enabledGroups={enabledGroups} onToggleGroup={toggle} hideEmpty={hideEmpty} onToggleHideEmpty={() => setHideEmpty((v) => !v)} loading={loading} />
        {error && <div className="border-b border-amber-200 bg-amber-50 px-3 py-2 text-[12px] text-amber-800">{error}</div>}
      </div>
      {!ready ? <div className="p-8 text-center text-slate-400">验证登录状态…</div> : visibleGroups.map((group) => <section key={group.id} className="mx-2 mb-4 bg-white">
        <GroupHeaderBar group={group} />
        {group.tables.map((table) => { const field: ContentField = group.id === 'news' ? 'news' : 'reason'; return <div key={table.id} className="mt-4 shadow-sm"><div className="flex flex-wrap items-center gap-x-2 rounded-t-lg border border-b-0 border-slate-200 bg-white px-3 py-2 text-[12px] text-slate-500"><span className="text-[14px] font-medium text-slate-700">{table.name}</span><span className="rounded bg-slate-100 px-1.5 py-0.5">{table.count} 只{/* 封板率未实现（后端恒为 null），先注释：· 封板率 {table.seal_rate == null ? '-' : `${table.seal_rate}%`} */}</span></div><BoardTable table={table} contentField={field} onSelect={(row, contentField) => setSelected({ row, contentField })} /></div>; })}
      </section>)}
      {!loading && ready && groups.length === 0 && <div className="p-8 text-center text-slate-400">暂无看板数据</div>}
      {selected && <BoardDetailDrawer row={selected.row} tradeDate={data?.date || ''} contentField={selected.contentField} onClose={() => setSelected(null)} />}
    </div>
  </main>;
}
