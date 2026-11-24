'use client';

import { useEffect, useState } from 'react';

import { API_BASE } from './apiBase';

/** 单个择时方案的仓位（内置方案 / 用户方案同一结构）。 */
export interface SchemePosition {
  scheme_id: string;
  name: string;
  /** 后端已按 10 字截断的展示名（全名在 `name`）。 */
  display_name: string;
  /** 内置方案短名（均衡/技术/均线/保守）；用户方案没有。 */
  short_name?: string;
  risk_profile?: string | null;
  /** 6 个指数仓位的均值 ×100（整数）；无数据为 null。 */
  position_pct: number | null;
  /** 逐指数仓位（0~1 小数）。 */
  positions?: Record<string, number | null>;
  /** 方案最后修改时间（ISO8601，UTC）；内置方案没有。 */
  updated_at?: string;
}

/** `GET /board/position-advice`：4 内置 + 1 个最新用户方案 + 下拉。 */
export interface PositionAdvice {
  requested_trade_date: string;
  /** 上游解析后的 as-of 交易日（YYYY-MM-DD）。 */
  trade_date: string | null;
  builtin: SchemePosition[];
  /** `updated_at` 最新的用户方案；没有用户方案时为 null。 */
  user_scheme: SchemePosition | null;
  /** 其余用户方案（最多 9 个，总展示上限 10）。 */
  user_schemes_more: SchemePosition[];
  user_schemes_total: number;
  missing?: string[];
  source?: string;
  error?: string;
  /** 上游瞬时失败时回显的最近一次成功值。 */
  stale?: boolean;
}

const POLL_MS = 60_000;

export function usePositionAdvice(tradeDate?: string | null): PositionAdvice | null {
  const [advice, setAdvice] = useState<PositionAdvice | null>(null);

  useEffect(() => {
    if (!tradeDate) return;
    let alive = true;
    const load = async () => {
      try {
        const url = `${API_BASE}/board/position-advice?trade_date=${encodeURIComponent(tradeDate)}`;
        const res = await fetch(url, { cache: 'no-store' });
        if (!res.ok) return; // 外部依赖失败：保留旧值/隐藏整块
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
  }, [tradeDate]);

  return advice;
}
