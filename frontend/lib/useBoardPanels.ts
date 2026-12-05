'use client';

import { useEffect, useState } from 'react';
import type { BoardPanels } from './boardTypes';

import { API_BASE } from './apiBase';

/**
 * 看板数据源（两种模式，互斥）：
 *
 * 1. `date` 为空 → **实时**：订阅 SSE `GET /board/first-board-auction/stream`（事件名 panels）。
 *    后端单生产者每 0.5s 构建一帧（与快照写入节奏对齐），内容不变不发帧；
 *    新连接立即补发最近一帧。断线由 EventSource 自动重连，期间保留旧数据。
 * 2. `date=YYYYMMDD` → **历史只读**：`GET /board/panels?date=` 一次性读库返回一帧。
 *    不轮询、不订阅、**不触发回放**（后端不切模式、不写库）。
 *
 * 切日期/切回实时会取消上一轮（SSE 关闭 / fetch abort），并清空旧帧，避免把
 * 上一个交易日的行显示在新日期下。
 */
export function useBoardPanels(enabled: boolean, date?: string | null) {
  const [data, setData] = useState<BoardPanels | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [connected, setConnected] = useState(false);
  const historical = Boolean(date);

  useEffect(() => {
    if (!enabled) return;
    setData(null);
    setError(null);

    // ── 历史：一次性读库（不刷新） ────────────────────────────────
    if (historical) {
      let alive = true;
      const ctrl = new AbortController();
      setLoading(true);
      setConnected(false);
      (async () => {
        try {
          const res = await fetch(
            `${API_BASE}/board/panels?date=${encodeURIComponent(date as string)}`,
            { signal: ctrl.signal },
          );
          if (!res.ok) throw new Error(`HTTP ${res.status}`);
          const frame = (await res.json()) as BoardPanels;
          if (!alive) return;
          setData(frame);
          setError(null);
        } catch (exc) {
          if (!alive || (exc as Error).name === 'AbortError') return;
          setError('历史数据加载失败（该交易日可能没有落库数据）');
        } finally {
          if (alive) setLoading(false);
        }
      })();
      return () => {
        alive = false;
        ctrl.abort();
      };
    }

    // ── 实时：SSE ─────────────────────────────────────────────────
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
  }, [enabled, historical, date]);

  return { data, loading, error, connected, historical };
}
