'use client';

import { useEffect, useState } from 'react';
import { StreamRecord, QuoteAlert } from './types';

const API_BASE = process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:8000';

export interface SSEEvent {
  kind: 'signal' | 'strategy';
  data: StreamRecord;
}

/**
 * 订阅 SSE 流。EventSource 无法自定义 header，故 token 走 query 参数（后端已支持）。
 * 返回最近最多 200 条事件（倒序）。
 */
export function useSSEStream(token: string | null) {
  const [events, setEvents] = useState<SSEEvent[]>([]);
  const [alerts, setAlerts] = useState<QuoteAlert[]>([]);
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    if (!token) return;
    const url = `${API_BASE}/sse/stream?token=${encodeURIComponent(token)}`;
    const es = new EventSource(url);

    es.onopen = () => setConnected(true);
    es.onerror = () => setConnected(false);

    const makeHandler = (kind: 'signal' | 'strategy') => (e: MessageEvent) => {
      try {
        const data = JSON.parse(e.data);
        setEvents((prev) => [{ kind, data }, ...prev].slice(0, 200));
      } catch {
        // 忽略非法帧
      }
    };

    es.addEventListener('signal', makeHandler('signal'));
    es.addEventListener('strategy', makeHandler('strategy'));

    const onAlert = (e: MessageEvent) => {
      try {
        const data = JSON.parse(e.data) as QuoteAlert;
        setAlerts((prev) => [data, ...prev].slice(0, 200));
      } catch {
        // 忽略非法帧
      }
    };
    es.addEventListener('quote_alert', onAlert);

    return () => {
      es.close();
      setConnected(false);
    };
  }, [token]);

  return { events, alerts, connected };
}
