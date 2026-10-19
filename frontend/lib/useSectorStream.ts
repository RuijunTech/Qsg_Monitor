'use client';

import { useEffect, useState } from 'react';
import { SectorIndex, SectorLeader } from './types';

import { API_BASE } from './apiBase';

export function useSectorStream() {
  const [indices, setIndices]   = useState<SectorIndex[]>([]);
  const [leaders, setLeaders]   = useState<SectorLeader[]>([]);
  const [connected, setConnected] = useState(false);

  useEffect(() => {
    const es = new EventSource(`${API_BASE}/sector/stream`);

    es.onopen  = () => setConnected(true);
    es.onerror = () => setConnected(false);

    es.addEventListener('sector_update', (e: MessageEvent) => {
      try {
        const data = JSON.parse(e.data);
        if (data.indices)     setIndices(data.indices);
        if (data.top_leaders) setLeaders(data.top_leaders);
      } catch { /* ignore */ }
    });

    return () => { es.close(); setConnected(false); };
  }, []);

  return { indices, leaders, connected };
}
