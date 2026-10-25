'use client';

import Link from 'next/link';
import { useBoardPanels } from '@/lib/useBoardPanels';
import CloseScoreTable from '@/components/board/CloseScoreTable';

const fmtDate = (value?: string | null) =>
  value && /^\d{8}$/.test(value) ? `${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6, 8)}` : '-';

/** `2026-10-20T15:05:10+08:00` → `2026-10-20 15:05:10`（只展示，不转时区）。 */
const fmtTime = (value?: string | null) =>
  value ? value.replace('T', ' ').replace(/([+-]\d{2}:\d{2}|Z)$/, '').slice(0, 19) : '-';

/**
 * 日终终值页（`/board/close`）：把 `model_score_close` 整表铺开看。
 *
 * 数据与看板同一个 SSE 帧（`model_score_close` 字段），不额外加后端端点：
 * 新连接会立刻补发最近一帧，收盘 15:05 写入 / 15:40 覆盖后自动刷新。
 */
export default function BoardClosePage() {
  const { data, loading, error } = useBoardPanels(true);
  const block = data?.model_score_close;

  return (
    <main className="flex h-dvh flex-col overflow-hidden bg-slate-100 text-slate-900">
      <div className="mx-auto flex min-h-0 w-full max-w-[1800px] flex-1 flex-col px-4 pb-4">
      <header className="mb-3 flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 pt-2 text-[12px]">
        <Link href="/board" className="text-sky-700 hover:underline">
          ← 返回看板
        </Link>
        <h1 className="m-0 text-[16px] leading-6 font-semibold">日终终值（model_score_close）</h1>
        <span className="text-slate-500">
          行情日期 <b className="font-mono font-normal text-slate-700">{fmtDate(data?.date)}</b>
        </span>
        {block ? (
          <span className="text-slate-500">
            {block.task_id || '-'} · 终值生成于 <b className="font-mono font-normal">{fmtTime(block.updated_at)}</b> · {block.rows} 行 / {block.data.length} 只
          </span>
        ) : null}
        {loading ? <span className="text-slate-400">加载中…</span> : null}
        {error ? <span className="text-amber-700">{error}</span> : null}
      </header>

      {block ? (
        <CloseScoreTable block={block} />
      ) : (
        <div className="p-10 text-center text-[13px] text-slate-400">
          {loading ? '加载中…' : '该交易日暂无终值数据（收盘后 15:05 生成，15:40 覆盖轮更新）'}
        </div>
      )}
      </div>
    </main>
  );
}
