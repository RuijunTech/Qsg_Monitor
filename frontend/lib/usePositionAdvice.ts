'use client';

import { useEffect, useState } from 'react';

import { API_BASE } from './apiBase';

/** 看板头部「仓位」：`GET /board/position-advice`（后端代理 market-timing）。 */
export interface PositionAdvice {
  requested_trade_date: string;
  /** 上游实际返回的交易日（无数据时会回退到上一交易日）。 */
  trade_date: string | null;
  count: number;
  avg_base_position: number | null;
  /** base_position 均值（先保留两位小数，如 0.08）× 100，如 8。 */
  position_pct: number | null;
  source?: string;
  error?: string;
}

const POLL_MS = 60_000;

export function usePositionAdvice(tradeDate?: string | null, limit = 20): PositionAdvice | null {
  const [advice, setAdvice] = useState<PositionAdvice | null>(null);

  useEffect(() => {
    if (!tradeDate) return;
    let alive = true;
    const load = async () => {
      try {
        const url = `${API_BASE}/board/position-advice?trade_date=${encodeURIComponent(tradeDate)}&limit=${limit}`;
        const res = await fetch(url, { cache: 'no-store' });
        if (!res.ok) return; // 外部依赖失败：保留旧值/隐藏徽标
        const data = (await res.json()) as PositionAdvice;
        if (alive) setAdvice(data);
      } catch {
        /* 忽略：看板主体不受影响 */
      }
    };
    void load();
    const timer = window.setInterval(load, POLL_MS);
    return () => {
      alive = false;
      window.clearInterval(timer);
    };
  }, [tradeDate, limit]);

  return advice;
}
