'use client';

import { useEffect, useState } from 'react';
import type { BoardPanels } from './boardTypes';

const API_BASE = process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:8000';

/**
 * 订阅看板 SSE 推流：GET /board/first-board-auction/stream，事件名 panels。
 * 后端单生产者每 0.5s 构建一帧（与快照写入节奏对齐），内容不变不发帧；
 * 新连接立即补发最近一帧。断线由 EventSource 自动重连，期间保留旧数据。
 */
export function useBoardPanels(enabled: boolean) {
  const [data, setData] = useState<BoardPanels | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    setLoading(true);
    const es = new EventSource(`${API_BASE}/board/first-board-auction/stream`);

    es.onopen = () => {
      if (!alive) return;
      setConnected(true);
      setError(null);
    };
    es.onerror = () => {
      // 含首次连接失败与断线；EventSource 内置自动重连，旧数据保留
      if (!alive) return;
      setConnected(false);
      setError('看板连接中断，自动重连中…');
    };
    es.addEventListener('panels', (e) => {
      if (!alive) return;
      try {
        setData(JSON.parse((e as MessageEvent).data));
        setLoading(false);
        setError(null);
      } catch {
        // 忽略非法帧
      }
    });

    return () => {
      alive = false;
      es.close();
      setConnected(false);
    };
  }, [enabled]);

  return { data, loading, error, connected };
}
