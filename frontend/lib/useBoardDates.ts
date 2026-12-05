'use client';

import { useEffect, useState } from 'react';

import { API_BASE } from './apiBase';

export interface BoardDateOption {
  trade_date: string; // YYYYMMDD
  rows: number; // 当日 6 张展示表的落库行数
}

/**
 * 「交易日」下拉的数据源：`GET /board/dates`（库里实际有看板数据的最近 N 个交易日）。
 *
 * - 与 `/quote/mode.available_dates`（扫 MDBX 目录）不同：那个只说明“那天有行情数据”，
 *   这里只列**真的能在看板展示**的日期；
 * - 纯读、只取一次（页面挂载时）；多取 1 天，便于前端剔除“今天”后仍保留 30 个历史日。
 */
export function useBoardDates(enabled: boolean, limit = 31) {
  const [dates, setDates] = useState<BoardDateOption[]>([]);
  const [today, setToday] = useState<string | null>(null);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    (async () => {
      try {
        const res = await fetch(`${API_BASE}/board/dates?limit=${limit}`);
        if (!res.ok) return;
        const payload = (await res.json()) as { today?: string; dates?: BoardDateOption[] };
        if (!alive) return;
        setDates(Array.isArray(payload.dates) ? payload.dates : []);
        setToday(payload.today ?? null);
      } catch {
        // 日期列表失败不阻断看板：下拉只剩「实时（今天）」
      }
    })();
    return () => {
      alive = false;
    };
  }, [enabled, limit]);

  return { dates, today };
}
