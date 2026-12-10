'use client';

import Link from 'next/link';
import { useEffect, useState } from 'react';

import { pctColor } from '@/components/board/theme';
import { API_BASE } from '@/lib/apiBase';
import type { SealRiskFrame } from '@/lib/sealRiskTypes';

const prob = (value: number | null) =>
  value == null ? '-' : `${(value * 100).toFixed(2)}%`;

const price = (value: number | null) => (value == null ? '-' : value.toFixed(2));

const pct = (value: number | null) =>
  value == null ? '-' : `${value > 0 ? '+' : ''}${value.toFixed(2)}%`;

/** 状态徽标配色：首封红、回封橙、炸板灰、触板未封蓝。 */
function stateStyle(label: string): string {
  if (label.startsWith('首封')) return 'bg-red-50 text-red-700 border-red-200';
  if (label.startsWith('回封')) return 'bg-orange-50 text-orange-700 border-orange-200';
  if (label.startsWith('炸板')) return 'bg-slate-100 text-slate-600 border-slate-200';
  if (label.startsWith('触板')) return 'bg-sky-50 text-sky-700 border-sky-200';
  return 'bg-white text-slate-400 border-slate-200';
}

const COLUMNS = [
  '股票名称',
  '股票代码',
  '触板时间',
  '封板时间',
  '封板概率',
  '炸板率',
  '状态',
  '当前价',
  '涨幅',
];

/**
 * 封板风险页（**静态展示**）。
 *
 * 只在加载时拉一次 `GET /board/seal-risk`（后端按封板概率降序返回），
 * 不订阅 SSE、不自动刷新、无列排序交互——要更新就刷新浏览器。
 * 数据时点看头部「数据时点」（后端返回的 updated_at）。
 */
export default function SealRiskPage() {
  const [data, setData] = useState<SealRiskFrame | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let alive = true;
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/board/seal-risk`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const frame = (await res.json()) as SealRiskFrame;
        if (!alive) return;
        setData(frame);
        setError(null);
      } catch {
        if (!alive) return;
        setError('数据加载失败（后端未启动或接口不可用）');
      } finally {
        if (alive) setLoading(false);
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  const rows = data?.rows || [];
  const sealed = rows.filter((row) => row.is_sealed).length;
  const broken = rows.filter((row) => row.seal_state.startsWith('炸板')).length;
  const touched = rows.filter((row) => row.seal_state.startsWith('触板')).length;

  return (
    <main className="flex h-dvh flex-col overflow-hidden bg-slate-100 text-slate-900">
      <div className="mx-auto flex min-h-0 w-full max-w-[1400px] flex-1 flex-col">
        <div className="mx-4 shrink-0">
          <header className="flex flex-wrap items-center justify-between gap-3 bg-white px-4 pt-2 pb-0">
            <div className="flex items-baseline gap-2">
              <h1 className="m-0 text-[16px] leading-6 font-semibold">封板风险</h1>
              <span className="text-[11px] text-slate-400">
                触板 → 封板 / 封板 → 炸板（静态快照，不自动刷新）
              </span>
            </div>
            <div className="flex items-center gap-3 text-[11px] text-slate-500">
              <span>行情日期 {data?.date || '-'}</span>
              <span>数据时点 {data?.updated_at || '-'}</span>
              <Link
                href="/board"
                className="rounded border border-slate-200 px-2 py-0.5 text-slate-600 hover:bg-slate-50"
              >
                ← 返回看板
              </Link>
            </div>
          </header>

          {/* 口径说明：未标定 + 两列条件不同，避免把概率当成功率 */}
          <div className="border-y border-amber-200 bg-amber-50 px-3 py-1.5 text-[11px] leading-5 text-amber-800">
            封板概率 / 炸板率均为<strong>模型原始输出、未做概率标定</strong>，不代表真实成功率；
            两者条件不同（触板→封板 vs 封板→炸板），<strong>不可互补换算</strong>。
            炸板率只在「当前仍封着」的行展示，其余显示 <code>-</code>。
          </div>

          <div className="flex flex-wrap items-center gap-4 bg-white px-4 py-1.5 text-[11px] text-slate-600">
            <span>
              共 <strong>{rows.length}</strong> 只
            </span>
            <span>
              当前封板 <strong className="text-red-600">{sealed}</strong>
            </span>
            <span>
              炸板 <strong className="text-slate-600">{broken}</strong>
            </span>
            <span>
              触板未封 <strong className="text-sky-600">{touched}</strong>
            </span>
            <span className="text-slate-400">
              名单 = 当日首板/连板盘中表（不套分数门槛，炸板后保留）
            </span>
          </div>
          {error && (
            <div className="border-b border-amber-200 bg-amber-50 px-3 py-1.5 text-[11px] text-amber-800">
              {error}
            </div>
          )}
        </div>

        <div className="flex min-h-0 flex-1 flex-col overflow-auto bg-white px-2 pb-4">
          <table className="w-full min-w-[980px] border-collapse text-[11px]">
            <thead className="sticky top-0 z-10 bg-slate-50 text-slate-500">
              <tr>
                {COLUMNS.map((label) => (
                  <th
                    key={label}
                    className={`border-b border-slate-200 px-2 py-1.5 text-left font-medium whitespace-nowrap ${
                      label === '当前价' || label === '涨幅' ? 'text-right' : ''
                    }`}
                  >
                    {label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.ts_code} className="border-b border-slate-100">
                  <td className="px-2 py-1 whitespace-nowrap">
                    <span
                      className={`mr-1 inline-block h-1.5 w-1.5 rounded-full ${row.is_sealed ? 'bg-red-500' : 'bg-slate-300'}`}
                    />
                    {row.name}
                  </td>
                  <td className="px-2 py-1 font-mono whitespace-nowrap text-slate-500">{row.code}</td>
                  <td className="px-2 py-1 font-mono whitespace-nowrap">{row.touch_time || '-'}</td>
                  <td className="px-2 py-1 font-mono whitespace-nowrap">{row.seal_time || '-'}</td>
                  <td className="px-2 py-1 font-mono whitespace-nowrap">
                    {row.seal_prob == null ? (
                      <span className="text-slate-400">-</span>
                    ) : (
                      <span className={row.seal_prob >= 0.7 ? 'text-red-600' : 'text-slate-700'}>
                        {prob(row.seal_prob)}
                      </span>
                    )}
                  </td>
                  <td className="px-2 py-1 font-mono whitespace-nowrap">
                    {row.seal_open_prob == null ? (
                      <span className="text-slate-300">-</span>
                    ) : (
                      <span className={row.seal_open_prob >= 0.5 ? 'text-amber-600' : 'text-slate-700'}>
                        {prob(row.seal_open_prob)}
                      </span>
                    )}
                  </td>
                  <td className="px-2 py-1 whitespace-nowrap">
                    {row.seal_state ? (
                      <span
                        className={`inline-block rounded border px-1.5 py-0.5 text-[10px] leading-4 ${stateStyle(row.seal_state)}`}
                      >
                        {row.seal_state}
                      </span>
                    ) : (
                      <span className="text-slate-300">-</span>
                    )}
                  </td>
                  <td className="px-2 py-1 text-right font-mono whitespace-nowrap">
                    {price(row.price)}
                  </td>
                  <td
                    className="px-2 py-1 text-right font-mono whitespace-nowrap"
                    style={{ color: pctColor(row.pct_chg) }}
                  >
                    {pct(row.pct_chg)}
                  </td>
                </tr>
              ))}
              {!loading && rows.length === 0 && (
                <tr>
                  <td colSpan={COLUMNS.length} className="px-2 py-10 text-center text-slate-400">
                    {error ? '暂无数据' : '当日暂无触板标的（名单来自首板盘中 / 连板盘中表；盘前为空属正常）'}
                  </td>
                </tr>
              )}
              {loading && (
                <tr>
                  <td colSpan={COLUMNS.length} className="px-2 py-10 text-center text-slate-400">
                    加载中…
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      </div>
    </main>
  );
}
