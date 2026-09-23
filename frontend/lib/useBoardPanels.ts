'use client';

import { useEffect, useState } from 'react';
import { authFetch } from './authClient';
import type { BoardPanels } from './boardTypes';

// 后端 first_board_auction_snapshot 由 0.5s 轮询写入、内容持续变化，
// 前端按此间隔跟随刷新。可用 NEXT_PUBLIC_BOARD_POLL_MS 覆盖。
const POLL_MS = Number(process.env.NEXT_PUBLIC_BOARD_POLL_MS ?? 2000);

export function useBoardPanels(date: string, enabled: boolean) {
  const [data, setData] = useState<BoardPanels | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const load = async (first: boolean) => {
      if (first) {
        setLoading(true);
        setError(null);
      }
      try {
        const response = await authFetch(`/board/first-board-auction?date=${encodeURIComponent(date)}`);
        if (!response.ok) throw new Error(`看板加载失败 (${response.status})`);
        const next = (await response.json()) as BoardPanels;
        if (!alive) return;
        setData(next);
        setError(null);
      } catch (cause: unknown) {
        if (!alive) return;
        // 轮询失败：保留上一份数据，仅提示（页面顶部错误条）
        setError(cause instanceof Error ? cause.message : '看板加载失败');
      } finally {
        if (alive) {
          if (first) setLoading(false);
          timer = setTimeout(() => void load(false), POLL_MS);
        }
      }
    };

    void load(true);
    return () => {
      alive = false;
      if (timer) clearTimeout(timer);
    };
  }, [date, enabled]);

  return { data, loading, error };
}
