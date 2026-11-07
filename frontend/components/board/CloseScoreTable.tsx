'use client';

import { useMemo, useState } from 'react';
import type { BoardCloseBlock } from '@/lib/boardTypes';
import { fmtModel } from './theme';

const CODE_KEY = '__code__';

// 动态列开关：渲染后端 outputs（得分值/封板概率/撤单因子等模型输出列）。
// 后端照常下发 outputs，此处控制是否渲染动态列。
const SHOW_DYNAMIC_COLUMNS = true;

/**
 * 日终终值表（`model_score_close`）的纯表格：只做展示/排序，不做门槛或列过滤。
 * 行来自后端附带的整块数据，列由 `SHOW_DYNAMIC_COLUMNS` 控制：
 * 当前仅渲染固定列（代码/名称），后端 `outputs` 里的动态模型列暂不展示。
 *
 * 容器负责给高度（`flex-1 min-h-0`），本组件只负责内部滚动。
 */
export default function CloseScoreTable({ block }: { block: BoardCloseBlock }) {
  const [sortKey, setSortKey] = useState<string>(CODE_KEY);
  const [asc, setAsc] = useState(true);
  const outputs = SHOW_DYNAMIC_COLUMNS ? block.outputs : [];

  const data = useMemo(() => {
    const rows = [...block.data];
    const dir = asc ? 1 : -1;
    rows.sort((a, b) => {
      if (sortKey === CODE_KEY) return a.ts_code < b.ts_code ? -dir : a.ts_code > b.ts_code ? dir : 0;
      const av = a.values?.[sortKey];
      const bv = b.values?.[sortKey];
      if (av == null || bv == null) return av == null ? (bv == null ? 0 : 1) : -1; // 缺失恒排末尾
      return av < bv ? -dir : av > bv ? dir : 0;
    });
    return rows;
  }, [block, sortKey, asc]);

  const toggleSort = (key: string) => {
    if (key === sortKey) setAsc((v) => !v);
    else {
      setSortKey(key);
      setAsc(key === CODE_KEY); // 数值列默认降序（先看高分）
    }
  };

  const arrow = (key: string) => (key === sortKey ? (asc ? ' ▲' : ' ▼') : '');

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-lg border border-slate-200 bg-white shadow-sm">
      <div className="min-h-0 flex-1 overflow-auto">
      <table className="w-full border-collapse text-[11px]">
        <thead className="sticky top-0 z-10 bg-slate-50 shadow-[inset_0_-1px_0_#e2e8f0]">
          <tr className="text-slate-500">
            <th className="cursor-pointer whitespace-nowrap px-2 py-1.5 text-left font-normal" onClick={() => toggleSort(CODE_KEY)}>
              代码{arrow(CODE_KEY)}
            </th>
            <th className="whitespace-nowrap px-2 py-1.5 text-left font-normal">名称</th>
            {outputs.map((out) => (
              <th
                key={out.key}
                title={out.key}
                className="cursor-pointer whitespace-nowrap px-2 py-1.5 text-right font-normal"
                onClick={() => toggleSort(out.key)}
              >
                {out.label}
                {arrow(out.key)}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {data.map((row) => (
            <tr key={row.ts_code} className="border-b border-slate-100 hover:bg-slate-50">
              <td className="whitespace-nowrap px-2 py-1 font-mono text-slate-700">{row.ts_code}</td>
              <td className="whitespace-nowrap px-2 py-1 text-slate-800">{row.name || '-'}</td>
              {outputs.map((out) => (
                <td key={out.key} className="whitespace-nowrap px-2 py-1 text-right font-mono text-slate-700">
                  {fmtModel(row.values?.[out.key], out.format)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
      </div>
    </div>
  );
}
