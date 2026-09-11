'use client';

import { useEffect, useState } from 'react';
import { SectorIndex, SectorLeader } from './types';

const API_BASE = process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:8000';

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
