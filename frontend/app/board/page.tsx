'use client';

import { useEffect, useMemo, useState } from 'react';
import { ensureFreshToken, redirectToLogin } from '@/lib/authClient';
import { useBoardPanels } from '@/lib/useBoardPanels';
import type { BoardRow } from '@/lib/boardTypes';
import BoardTable, { type ContentField } from '@/components/board/BoardTable';
import BoardToolbar from '@/components/board/BoardToolbar';
import GroupHeaderBar from '@/components/board/GroupHeaderBar';
import BoardDetailDrawer from '@/components/board/BoardDetailDrawer';

// ── 高度分派：纯 flex 布局，不写任何 px 常量 ──────────────────────────
// main 锁定 h-dvh：标题/工具栏 shrink-0，分组区 flex-1；每个 section flex-1（组等高），
// section 内每张表 flex-1（表等高），表体 flex-1 min-h-0 overflow-auto。
// 结果：6 张表永远正好铺满一屏，任何视口高度都不出纵向滚动条（2560 纵向就在这段）；
// 视口变矮时每表少看几行（行高固定，不压扁），多出来的行在各表内滚动。
// 表体另有 4.5rem 保底（表头 + 1 行），视口 < ~1000px 时才咬住，保证每表至少一行可见。
// 关键：section / 表格 wrapper / 表体 三级都必须带 min-h-0 —— flex 子项默认最小高度是
// 内容高度，少了 min-h-0 就会拒绝收缩（54 行的表把整组撑长、自己反而不滚），这是踩过的坑。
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

  return <main className="flex h-dvh flex-col overflow-hidden bg-slate-100 text-slate-900">
    <div className="mx-auto flex min-h-0 w-full max-w-[1800px] flex-1 flex-col">
      <div className="mx-4 shrink-0">
        <header className="flex flex-wrap items-center justify-between gap-3 bg-white px-4 pt-3 pb-0">
          <h1 className="m-0 text-lg font-semibold">策略分组监控看板</h1>
        </header>
        <BoardToolbar dataDate={data?.date} enabledGroups={enabledGroups} onToggleGroup={toggle} hideEmpty={hideEmpty} onToggleHideEmpty={() => setHideEmpty((v) => !v)} loading={loading} />
        {error && <div className="border-b border-amber-200 bg-amber-50 px-3 py-2 text-[12px] text-amber-800">{error}</div>}
      </div>
      {/* 分组区：flex-1 吃掉剩余高度，每组/每表再等比平分；表体有 12rem 保底，小屏时只在这层滚 */}
      <div className="flex min-h-0 flex-1 flex-col overflow-y-auto px-2">
        {!ready ? <div className="p-8 text-center text-slate-400">验证登录状态…</div> : visibleGroups.map((group) => <section key={group.id} className="mb-4 flex min-h-0 flex-1 flex-col bg-white">
          <GroupHeaderBar group={group} />
          {group.tables.map((table) => { const field: ContentField = group.id === 'news' ? 'news' : 'reason'; return <div key={table.id} className="mt-4 flex min-h-0 flex-1 flex-col shadow-sm"><div className="flex shrink-0 flex-wrap items-center gap-x-2 rounded-t-lg border border-b-0 border-slate-200 bg-white px-3 py-2 text-[12px] text-slate-500"><span className="text-[14px] font-medium text-slate-700">{table.name}</span><span className="rounded bg-slate-100 px-1.5 py-0.5">{table.count} 只{/* 封板率未实现（后端恒为 null），先注释：· 封板率 {table.seal_rate == null ? '-' : `${table.seal_rate}%`} */}</span></div><BoardTable table={table} contentField={field} onSelect={(row, contentField) => setSelected({ row, contentField })} /></div>; })}
        </section>)}
        {!loading && ready && groups.length === 0 && <div className="p-8 text-center text-slate-400">暂无看板数据</div>}
      </div>
    </div>
    {selected && <BoardDetailDrawer row={selected.row} tradeDate={data?.date || ''} contentField={selected.contentField} onClose={() => setSelected(null)} />}
  </main>;
}
