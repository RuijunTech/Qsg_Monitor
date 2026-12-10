'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

import { API_BASE } from './apiBase';
import type {
  LimitUpLogDateOption,
  LimitUpLogFeatures,
  LimitUpLogPayload,
  LimitUpLogRow,
} from './limitUpLogTypes';

/**
 * 日志页的交易日下拉：`GET /board/limit-up-log/dates`（真的写过触板/炸板日志的日期）。
 *
 * 与 `useBoardDates`（看板快照表）口径不同：那些日期即使有看板数据，也未必有日志。
 * 纯读、只取一次；失败不阻断页面（下拉为空，用户仍可看 URL 指定的日期）。
 */
export function useLimitUpLogDates(enabled: boolean, limit = 90) {
  const [dates, setDates] = useState<LimitUpLogDateOption[]>([]);
  const [today, setToday] = useState<string | null>(null);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/board/limit-up-log/dates?limit=${limit}`);
        if (!res.ok) return;
        const payload = (await res.json()) as {
          today?: string;
          dates?: LimitUpLogDateOption[];
        };
        if (!alive) return;
        setDates(Array.isArray(payload.dates) ? payload.dates : []);
        setToday(payload.today ?? null);
      } catch {
        // 日期列表失败不阻断：页面仍可展示 URL 指定/默认日期
      }
    })();
    return () => {
      alive = false;
    };
  }, [enabled, limit]);

  return { dates, today };
}

/**
 * 某个交易日的日志行：`GET /board/limit-up-log?date=&collapse=`。
 *
 * `collapse=true`（默认）时后端按股票合并：同一票的触板/炸板只出一行，
 * 炸板信息放到 `break_*` 字段；`collapse=false` 返回原始事件行。
 * 切日期/切换合并模式会取消上一轮请求并清空旧数据；`refresh()` 供刷新按钮
 * 与今天的定时刷新用。
 */
export function useLimitUpLog(
  date: string,
  collapse = true,
  minSealProb: number | null = null,
) {
  const [data, setData] = useState<LimitUpLogPayload | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const seq = useRef(0);

  const load = useCallback(
    async (targetDate: string) => {
      if (!targetDate) return;
      const id = ++seq.current;
      setLoading(true);
      try {
        const query = new URLSearchParams({
          date: targetDate,
          collapse: collapse ? 'true' : 'false',
        });
        if (minSealProb != null) query.set('min_seal_prob', String(minSealProb));
        const res = await fetch(`${API_BASE}/board/limit-up-log?${query.toString()}`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const payload = (await res.json()) as LimitUpLogPayload;
        if (id !== seq.current) return;
        setData(payload);
        setError(null);
      } catch (exc) {
        if (id !== seq.current) return;
        setError(`日志加载失败：${(exc as Error).message}`);
      } finally {
        if (id === seq.current) setLoading(false);
      }
    },
    [collapse, minSealProb],
  );

  useEffect(() => {
    setData(null);
    setError(null);
    if (!date) {
      setLoading(false);
      return;
    }
    void load(date);
    // 切日期/合并模式：让更早的响应失效
    return () => {
      seq.current += 1;
    };
  }, [date, collapse, minSealProb, load]);

  const refresh = useCallback(() => load(date), [date, load]);

  return { data, loading, error, refresh };
}

/** 单行 249 参数（展开时才取）；调用方负责缓存。 */
export async function fetchLimitUpLogFeatures(
  row: Pick<LimitUpLogRow, 'trade_date' | 'ts_code' | 'event_type'>,
): Promise<LimitUpLogFeatures> {
  const query = new URLSearchParams({
    date: row.trade_date,
    ts_code: row.ts_code,
    event_type: row.event_type,
  });
  const res = await fetch(`${API_BASE}/board/limit-up-log/features?${query.toString()}`);
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return (await res.json()) as LimitUpLogFeatures;
}
