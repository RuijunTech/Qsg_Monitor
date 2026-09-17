'use client';

import { useEffect, useState } from 'react';
import { authFetch } from './authClient';
import type { BoardPanels } from './boardTypes';

export function useBoardPanels(date: string, enabled: boolean) {
  const [data, setData] = useState<BoardPanels | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    setLoading(true);
    setError(null);
    authFetch(`/board/panels?date=${encodeURIComponent(date)}`)
      .then(async (response) => {
        if (!response.ok) throw new Error(`看板加载失败 (${response.status})`);
        return response.json() as Promise<BoardPanels>;
      })
      .then((next) => { if (alive) setData(next); })
      .catch((cause: unknown) => { if (alive) setError(cause instanceof Error ? cause.message : '看板加载失败'); })
      .finally(() => { if (alive) setLoading(false); });
    return () => { alive = false; };
  }, [date, enabled]);

  return { data, loading, error };
}
