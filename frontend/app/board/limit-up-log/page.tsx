'use client';

import Link from 'next/link';
import { useCallback, useEffect, useMemo, useState } from 'react';

import { useLimitUpLog, useLimitUpLogDates } from '@/lib/useLimitUpLog';
import type { LimitUpLogRow } from '@/lib/limitUpLogTypes';

const fmtDate = (value?: string | null) =>
  value && /^\d{8}$/.test(value)
    ? `${value.slice(0, 4)}-${value.slice(4, 6)}-${value.slice(6, 8)}`
    : '-';

const fmtPrice = (value?: number | null) =>
  value == null || Number.isNaN(value) ? '-' : value.toFixed(2);

const fmtPct = (value?: number | null) =>
  value == null || Number.isNaN(value) ? '-' : `${value > 0 ? '+' : ''}${value.toFixed(2)}%`;

/** `seal_prob` 是 [0,1] 概率，展示为百分比。 */
const fmtProb = (value?: number | null) =>
  value == null || Number.isNaN(value) ? '-' : `${(value * 100).toFixed(2)}%`;

const rowKeyOf = (row: Pick<LimitUpLogRow, 'ts_code' | 'event_type'>) =>
  `${row.ts_code}|${row.event_type}`;

const CODE_KEY = '__code__';
const TIME_KEY = '__time__';

type SortKey = typeof CODE_KEY | typeof TIME_KEY | keyof LimitUpLogRow;

const sortValue = (row: LimitUpLogRow, key: SortKey): string | number | null => {
  if (key === CODE_KEY) return row.ts_code;
  if (key === TIME_KEY) return row.tick_time;
  const value = row[key as keyof LimitUpLogRow];
  return typeof value === 'number' || typeof value === 'string' ? value : null;
};

/**
 * 首次触板/炸板日志页（`/board/limit-up-log`）：按交易日展示 `limit_up_first_log`。
 *
 * 日期来源：
 * - 从看板点进来时带 `?date=YYYYMMDD`（看板当前选中的交易日）；
 * - 否则默认「今天」（今天有日志时），再否则最近一个有日志的交易日；
 * - 下拉列出**真的写过日志**的日期（`/board/limit-up-log/dates`）。
 *
 * 列表只取主字段，不展示 249 参数（参数接口保留在后端）。
 * 今天的数据会边写边涨：默认每 15s 自动刷新，可手动关闭。
 */
export default function LimitUpLogPage() {
  const [ready, setReady] = useState(false);
  const [date, setDate] = useState('');
  const [autoRefresh, setAutoRefresh] = useState(true);
  /** 每票一行（后端按 ts_code 合并触板/炸板）；关闭则展示原始事件行。默认去重。 */
  const [collapse, setCollapse] = useState(true);
  /** 封板概率阈值（百分数输入框，默认 83.3%）。 */
  const [minProbInput, setMinProbInput] = useState('83.3');
  /** 实际生效的阈值（0~1）；null = 不过滤。 */
  const [minSealProb, setMinSealProb] = useState<number | null>(0.833);
  const [sortKey, setSortKey] = useState<SortKey>(TIME_KEY);
  const [asc, setAsc] = useState(true);

  const { dates, today } = useLimitUpLogDates(ready);
  const { data, loading, error, refresh } = useLimitUpLog(date, collapse, minSealProb);

  // 输入框防抖：避免每敲一位就发一次请求。空 = 不过滤。
  useEffect(() => {
    const timer = window.setTimeout(() => {
      const raw = minProbInput.trim();
      const value = Number(raw);
      setMinSealProb(
        raw === '' || !Number.isFinite(value)
          ? null
          : Math.min(100, Math.max(0, value)) / 100,
      );
    }, 350);
    return () => window.clearTimeout(timer);
  }, [minProbInput]);

  // 首屏：URL 带 date 就用它（看板传过来的当前交易日），否则由日期列表兜底。
  useEffect(() => {
    const wanted = new URLSearchParams(window.location.search).get('date') ?? '';
    setDate(/^\d{8}$/.test(wanted) ? wanted : '');
    setReady(true);
  }, []);

  // 没有指定日期时：优先今天（有日志），否则最近一个有日志的交易日。
  useEffect(() => {
    if (date || dates.length === 0) return;
    const preferred = dates.find((item) => item.trade_date === today) ?? dates[0];
    setDate(preferred.trade_date);
  }, [date, dates, today]);

  const isToday = Boolean(date && today && date === today);

  // 今天仍在写日志：定时刷新（历史日期是只读快照，不轮询）。
  useEffect(() => {
    if (!isToday || !autoRefresh) return;
    const timer = window.setInterval(() => void refresh(), 15_000);
    return () => window.clearInterval(timer);
  }, [isToday, autoRefresh, refresh]);

  const rows = useMemo(() => {
    const list = [...(data?.rows ?? [])];
    const dir = asc ? 1 : -1;
    list.sort((a, b) => {
      const av = sortValue(a, sortKey);
      const bv = sortValue(b, sortKey);
      if (av == null || bv == null) return av == null ? (bv == null ? 0 : 1) : -1; // 缺失恒排末尾
      if (av < bv) return -dir;
      if (av > bv) return dir;
      // 同时间按代码稳定排序，避免刷新时行乱跳
      return a.ts_code < b.ts_code ? -1 : a.ts_code > b.ts_code ? 1 : 0;
    });
    return list;
  }, [data, sortKey, asc]);

  const toggleSort = useCallback(
    (key: SortKey) => {
      if (key === sortKey) setAsc((value) => !value);
      else {
        setSortKey(key);
        setAsc(key === TIME_KEY || key === CODE_KEY);
      }
    },
    [sortKey],
  );

  const arrow = (key: SortKey) => (key === sortKey ? (asc ? ' ▲' : ' ▼') : '');

  // URL 指定的日期可能不在下拉列表里（如看板选的日期当天没日志）：补一个选项，避免选中项丢失。
  const options = useMemo(() => {
    if (!date || dates.some((item) => item.trade_date === date)) return dates;
    return [{ trade_date: date, rows: 0, first_touch: 0, first_break: 0 }, ...dates];
  }, [date, dates]);

  const summary = data?.summary;

  return (
    <main className="flex h-dvh flex-col overflow-hidden bg-slate-100 text-slate-900">
      <div className="mx-auto flex min-h-0 w-full max-w-[1800px] flex-1 flex-col px-4 pb-4">
        <header className="mb-2 flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 pt-2 text-[12px]">
          <Link href="/board" className="text-sky-700 hover:underline">
            ← 返回看板
          </Link>
          <h1 className="m-0 text-[16px] leading-6 font-semibold">首次触板/炸板日志</h1>
          <span className="text-slate-500">
            交易日：
            <select
              className="ml-1 rounded border border-slate-300 bg-white px-1 py-0.5 text-[12px] text-slate-700"
              value={date}
              onChange={(event) => setDate(event.target.value)}
              title="只列出真的写过触板/炸板日志的交易日"
            >
              {options.length === 0 ? <option value="">暂无日志日期</option> : null}
              {options.map((item) => (
                <option key={item.trade_date} value={item.trade_date}>
                  {fmtDate(item.trade_date)}
                  {item.trade_date === today ? '（今天）' : ''}
                </option>
              ))}
            </select>
          </span>
          {summary ? (
            <span className="rounded bg-white px-1.5 py-0.5 text-[11px] leading-4 text-slate-600 shadow-sm">
              共{' '}
              <b className="font-mono font-normal">{summary.rows}</b>
              {summary.merged > 0 ? ' 只' : ' 行'}
            </span>
          ) : null}
          <span className="ml-auto flex items-center gap-2">
            <label className="flex items-center gap-1 text-[11px] whitespace-nowrap text-slate-500" title="只展示封板概率不低于该阈值的股票；清空输入框 = 不过滤">
              封板概率 ≥
              <input
                type="number"
                min={0}
                max={100}
                step={0.1}
                value={minProbInput}
                onChange={(event) => setMinProbInput(event.target.value)}
                className="w-16 rounded border border-slate-300 bg-white px-1 py-0.5 text-right font-mono text-[11px] text-slate-700 outline-none focus:border-sky-500"
              />
              %
            </label>
            <label className="flex items-center gap-1 text-[11px] whitespace-nowrap text-slate-500" title="同一股票的触板+炸板只保留一行（保留最早事件）">
              <input
                type="checkbox"
                checked={collapse}
                onChange={() => setCollapse((value) => !value)}
              />
              每票一行
            </label>
            {isToday ? (
              <label className="flex items-center gap-1 text-[11px] whitespace-nowrap text-slate-500">
                <input
                  type="checkbox"
                  checked={autoRefresh}
                  onChange={() => setAutoRefresh((value) => !value)}
                />
                自动刷新（15s）
              </label>
            ) : (
              <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[11px] leading-4 font-semibold text-amber-800">
                历史 · 只读
              </span>
            )}
            <button
              type="button"
              onClick={() => void refresh()}
              className="rounded border border-slate-300 bg-white px-2 py-0.5 text-[11px] text-slate-600 hover:bg-slate-50"
            >
              刷新
            </button>
            {loading ? <span className="text-[11px] text-slate-400">加载中…</span> : null}
            {error ? <span className="text-[11px] text-amber-700">{error}</span> : null}
          </span>
        </header>

        <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-lg border border-slate-200 bg-white shadow-sm">
          <div className="min-h-0 flex-1 overflow-auto">
            <table className="w-full border-collapse text-[11px]">
              <thead className="sticky top-0 z-10 bg-slate-50 shadow-[inset_0_-1px_0_#e2e8f0]">
                <tr className="text-slate-500">
                  <th className="cursor-pointer whitespace-nowrap px-2 py-1.5 text-left font-normal" onClick={() => toggleSort(TIME_KEY)}>
                    首次时间{arrow(TIME_KEY)}
                  </th>
                  <th className="cursor-pointer whitespace-nowrap px-2 py-1.5 text-left font-normal" onClick={() => toggleSort(CODE_KEY)}>
                    代码{arrow(CODE_KEY)}
                  </th>
                  <th className="whitespace-nowrap px-2 py-1.5 text-left font-normal">名称</th>
                  <th className="cursor-pointer whitespace-nowrap px-2 py-1.5 text-right font-normal" onClick={() => toggleSort('price')}>
                    现价{arrow('price')}
                  </th>
                  <th className="cursor-pointer whitespace-nowrap px-2 py-1.5 text-right font-normal" onClick={() => toggleSort('upper_limit')}>
                    涨停价{arrow('upper_limit')}
                  </th>
                  <th className="cursor-pointer whitespace-nowrap px-2 py-1.5 text-right font-normal" onClick={() => toggleSort('pct_chg')}>
                    涨幅{arrow('pct_chg')}
                  </th>
                  <th className="cursor-pointer whitespace-nowrap px-2 py-1.5 text-right font-normal" onClick={() => toggleSort('seal_prob')}>
                    模型分{arrow('seal_prob')}
                  </th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => {
                  const key = rowKeyOf(row);
                  return (
                    <tr key={key} className="border-b border-slate-100 hover:bg-slate-50">
                      <td className="whitespace-nowrap px-2 py-1 font-mono text-slate-700">{row.tick_time || '-'}</td>
                      <td className="whitespace-nowrap px-2 py-1 font-mono text-slate-700">{row.ts_code}</td>
                      <td className="whitespace-nowrap px-2 py-1 text-slate-800">{row.name || '-'}</td>
                      <td className="whitespace-nowrap px-2 py-1 text-right font-mono tabular-nums text-slate-700">{fmtPrice(row.price)}</td>
                      <td className="whitespace-nowrap px-2 py-1 text-right font-mono tabular-nums text-slate-700">{fmtPrice(row.upper_limit)}</td>
                      <td className={`whitespace-nowrap px-2 py-1 text-right font-mono tabular-nums ${(row.pct_chg ?? 0) >= 0 ? 'text-red-600' : 'text-emerald-600'}`}>
                        {fmtPct(row.pct_chg)}
                      </td>
                      <td className="whitespace-nowrap px-2 py-1 text-right font-mono tabular-nums text-slate-700">{fmtProb(row.seal_prob)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
            {rows.length === 0 && !loading ? (
              <div className="p-10 text-center text-[13px] text-slate-400">
                {date ? '该交易日暂无首次触板/炸板日志' : '暂无可用日志日期'}
              </div>
            ) : null}
          </div>
        </div>
      </div>
    </main>
  );
}
