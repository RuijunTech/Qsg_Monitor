'use client';

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { authFetch, getToken } from '@/lib/authClient';
import { useSSEStream } from '@/lib/useSSEStream';
import { Subscription } from '@/lib/types';

export default function MonitorPage() {
  const router = useRouter();
  const [token, setToken] = useState<string | null>(null);
  const [subs, setSubs] = useState<Subscription[]>([]);
  const { events, connected } = useSSEStream(token);

  useEffect(() => {
    const t = getToken();
    if (!t) {
      router.push('/login');
      return;
    }
    setToken(t);
  }, [router]);

  async function refreshSubs() {
    const resp = await authFetch('/subscriptions');
    if (resp.ok) setSubs(await resp.json());
  }

  async function createSub() {
    await authFetch('/subscriptions', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        name: '我的订阅',
        filter: { signal_ids: ['pct_change', 'turnover_norm'], min_score: 0.05 },
      }),
    });
    await refreshSubs();
  }

  return (
    <main style={{ padding: 24 }}>
      <h1>
        监控看板 {connected ? <span style={{ color: 'green' }}>● 已连接</span> : <span style={{ color: 'gray' }}>○ 未连接</span>}
      </h1>

      <section>
        <h2>订阅</h2>
        <button onClick={createSub}>创建订阅</button>
        <button onClick={refreshSubs} style={{ marginLeft: 8 }}>刷新</button>
        <ul>
          {subs.map((s) => (
            <li key={s.id}>
              {s.name} — {s.filter.signal_ids?.join(',') || '全部信号'}
            </li>
          ))}
        </ul>
      </section>

      <section>
        <h2>实时事件（最近 200 条）</h2>
        <ul>
          {events.map((e, i) => (
            <li key={i}>
              [{e.kind}] {'signal_id' in e.data ? e.data.signal_id : e.data.strategy_id} — {e.data.symbol} — score={e.data.score.toFixed(4)}
            </li>
          ))}
        </ul>
      </section>
    </main>
  );
}
