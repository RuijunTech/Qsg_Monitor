'use client';

import { useState } from 'react';
import type { BoardRow } from '@/lib/boardTypes';
import StockChart from '@/components/StockChart';
import type { ContentField } from './BoardTable';

export default function BoardDetailDrawer({ row, tradeDate, contentField, inline, onClose }: { row: BoardRow | null; tradeDate: string; contentField: ContentField; inline?: boolean; onClose: () => void }) {
  const [open, setOpen] = useState(true);
  if (!row || !open) return null;
  const title = contentField === 'news' ? '新闻事件' : '异动原因';
  const body = <div className="space-y-3 p-4"><StockChart code={row.code || ''} tradeDate={tradeDate} height={260} /><dl className="grid grid-cols-[80px_1fr] gap-y-2 text-[13px]"><dt className="text-slate-500">代码</dt><dd>{row.code || '-'}</dd><dt className="text-slate-500">名称</dt><dd>{row.name || '-'}</dd><dt className="text-slate-500">{title}</dt><dd className="break-words text-slate-700">{contentField === 'news' ? row.news || '-' : row.reason || '-'}</dd><dt className="text-slate-500">概念</dt><dd>{row.topics?.join(' / ') || '-'}</dd></dl></div>;
  if (inline) return <div className="border border-slate-200 bg-white"><div className="flex items-center justify-between border-b border-slate-200 px-3 py-2 text-sm font-semibold"><span>{row.code} {row.name}</span><button onClick={() => { setOpen(false); onClose(); }} aria-label="关闭详情">×</button></div>{body}</div>;
  return <aside className="fixed inset-y-0 right-0 z-40 w-[min(420px,100vw)] overflow-y-auto border-l border-slate-200 bg-white shadow-xl"><div className="sticky top-0 flex items-center justify-between border-b border-slate-200 bg-white px-4 py-3 text-sm font-semibold"><span>{row.code} {row.name}</span><button onClick={() => { setOpen(false); onClose(); }} aria-label="关闭详情">×</button></div>{body}</aside>;
}
