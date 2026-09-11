'use client';

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { authFetch, getToken } from '@/lib/authClient';
import { useSSEStream } from '@/lib/useSSEStream';
import { useSectorStream } from '@/lib/useSectorStream';
import { Subscription } from '@/lib/types';

export default function MonitorPage() {
  const router = useRouter();
  const [token, setToken] = useState<string | null>(null);
  const [subs, setSubs]   = useState<Subscription[]>([]);
  const { events, alerts, connected } = useSSEStream(token);
  const { indices, leaders, connected: sectorConnected } = useSectorStream();

  useEffect(() => {
    const t = getToken();
    if (!t) { router.push('/login'); return; }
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

  const KIND_LABEL: Record<string, string> = {
    pct_change_8:       '涨幅 > 8%',
    open_board:         '开盘封板',
    consecutive_board:  '连板',
  };

  // 题材指数排序：涨幅大的排前面
  const sortedIndices = [...indices].sort((a, b) => b.pct_chg - a.pct_chg);

  // 颜色辅助
  const pctColor = (v: number) =>
    v > 0 ? '#c0392b' : v < 0 ? '#27ae60' : '#555';

  return (
    <main style={{ padding: 24, fontFamily: 'monospace' }}>
      {/* ── 标题栏 ── */}
      <h1 style={{ marginBottom: 16 }}>
        监控看板&nbsp;
        {connected
          ? <span style={{ color: 'green',  fontSize: 14 }}>● 行情已连接</span>
          : <span style={{ color: '#aaa',   fontSize: 14 }}>○ 行情未连接</span>}
        &nbsp;&nbsp;
        {sectorConnected
          ? <span style={{ color: '#2980b9', fontSize: 14 }}>● 题材已连接</span>
          : <span style={{ color: '#aaa',    fontSize: 14 }}>○ 题材未连接</span>}
      </h1>

      {/* ── 题材指数 ── */}
      <section style={{ marginBottom: 24 }}>
        <h2 style={{ marginBottom: 8 }}>
          题材指数 <span style={{ fontWeight: 'normal', fontSize: 13, color: '#888' }}>
            （活跃 {sortedIndices.filter(i => i.active).length} / 共 {sortedIndices.length} 个）
          </span>
        </h2>
        {sortedIndices.length === 0 ? (
          <p style={{ color: '#aaa' }}>等待数据…（仅交易时段有实时更新）</p>
        ) : (
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
            {sortedIndices.slice(0, 30).map(idx => (
              <div key={idx.ts_code} style={{
                border: '1px solid #ddd',
                borderRadius: 6,
                padding: '6px 10px',
                minWidth: 140,
                background: idx.active ? '#fff' : '#f9f9f9',
                opacity: idx.active ? 1 : 0.6,
              }}>
                <div style={{ fontSize: 13, fontWeight: 'bold', marginBottom: 2 }}>
                  {idx.name}
                </div>
                <div style={{ color: pctColor(idx.pct_chg), fontSize: 15 }}>
                  {idx.pct_chg > 0 ? '+' : ''}{idx.pct_chg.toFixed(2)}%
                </div>
                <div style={{ fontSize: 11, color: '#888' }}>
                  {idx.active_n}/{idx.member_n} 只
                </div>
              </div>
            ))}
          </div>
        )}
      </section>

      {/* ── 打板看板 ── */}
      <section style={{ marginBottom: 24 }}>
        <h2>打板看板</h2>
        <div style={{ display: 'flex', gap: 24 }}>
          {(['pct_change_8', 'open_board', 'consecutive_board'] as const).map(k => {
            const items = alerts.filter(a => a.kind === k);
            return (
              <div key={k} style={{ flex: 1 }}>
                <h3>{KIND_LABEL[k]}（{items.length}）</h3>
                <ul style={{ paddingLeft: 16 }}>
                  {items.map((a, i) => (
                    <li key={`${a.code}-${i}`} style={{ marginBottom: 4, fontSize: 13 }}>
                      <span style={{ color: '#c0392b', fontWeight: 'bold' }}>{a.code}</span>
                      &nbsp;{a.price.toFixed(2)}&nbsp;
                      <span style={{ color: '#c0392b' }}>{(a.pct * 100).toFixed(1)}%</span>
                      {a.kind === 'consecutive_board'
                        ? <span style={{ color: '#e67e22' }}>&nbsp;{a.limit_times}板</span>
                        : null}
                      <span style={{ color: '#aaa', fontSize: 11 }}>&nbsp;{a.time}</span>
                    </li>
                  ))}
                </ul>
              </div>
            );
          })}
        </div>
      </section>

      {/* ── 订阅 ── */}
      <section style={{ marginBottom: 24 }}>
        <h2>订阅</h2>
        <button onClick={createSub}>创建订阅</button>
        <button onClick={refreshSubs} style={{ marginLeft: 8 }}>刷新</button>
        <ul>
          {subs.map(s => (
            <li key={s.id} style={{ fontSize: 13 }}>
              {s.name} — {s.filter.signal_ids?.join(',') || '全部信号'}
            </li>
          ))}
        </ul>
      </section>

      {/* ── 实时事件 ── */}
      <section>
        <h2>实时事件（最近 50 条）</h2>
        <ul style={{ fontFamily: 'monospace', fontSize: 12 }}>
          {events.slice(0, 50).map((e, i) => (
            <li key={i} style={{ marginBottom: 2 }}>
              [{e.kind}]&nbsp;
              {'signal_id' in e.data ? e.data.signal_id : e.data.strategy_id}
              &nbsp;—&nbsp;{e.data.symbol}
              &nbsp;score={e.data.score.toFixed(4)}
            </li>
          ))}
        </ul>
      </section>
    </main>
  );
}
