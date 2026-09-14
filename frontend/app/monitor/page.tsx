'use client';

import { useEffect, useState } from 'react';
import { useRouter } from 'next/navigation';
import { authFetch, getToken } from '@/lib/authClient';
import { useSSEStream } from '@/lib/useSSEStream';
import { useSectorStream } from '@/lib/useSectorStream';
import { Subscription } from '@/lib/types';
import MarketTables from '@/components/MarketTables';
import QuoteModeBar from '@/components/QuoteModeBar';

export default function MonitorPage() {
  const router = useRouter();
  const [token, setToken] = useState<string | null>(null);
  const [subs, setSubs] = useState<Subscription[]>([]);
  const [activeTab, setActiveTab] = useState<'market' | 'sector' | 'alerts'>('market');

  const { events, alerts, connected }             = useSSEStream(token);
  const { indices, connected: sectorConnected }   = useSectorStream();

  // 行情监控（市场时间 / 连接状态 / 累计 tick，来自 MarketSnapshotStore 快照）
  const [monitor, setMonitor] = useState<{connected: boolean; market_time: string; tick_count: number}>({
    connected: false, market_time: '', tick_count: 0,
  });

  useEffect(() => {
    const poll = async () => {
      try {
        const resp = await authFetch('/market/monitor');
        if (resp.ok) setMonitor(await resp.json());
      } catch { /* 忽略 */ }
    };
    poll();
    const t = setInterval(poll, 3000);
    return () => clearInterval(t);
  }, []);

  useEffect(() => {
    const t = getToken();
    if (!t) { router.push('/login'); return; }
    setToken(t);
    refreshSubs();
  }, [router]);

  async function refreshSubs() {
    const resp = await authFetch('/subscriptions');
    if (resp.ok) setSubs(await resp.json());
  }

  const KIND_LABEL: Record<string, string> = {
    pct_change_8: '涨幅>8%', open_board: '开盘封板', consecutive_board: '连板',
  };

  const pctColor = (v: number) => v > 0 ? '#c0392b' : v < 0 ? '#27ae60' : '#555';
  const sortedIndices = [...indices].sort((a, b) => b.pct_chg - a.pct_chg);

  const tabStyle = (t: string) => ({
    padding: '6px 16px', cursor: 'pointer',
    borderBottom: activeTab === t ? '2px solid #2980b9' : '2px solid transparent',
    color: activeTab === t ? '#2980b9' : '#555',
    background: 'none', border: 'none',
    fontSize: 14, fontWeight: activeTab === t ? 'bold' : 'normal',
  } as React.CSSProperties);

  return (
    <main style={{ padding: '16px 24px', fontFamily: 'system-ui, sans-serif' }}>
      {/* 标题栏 */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 16 }}>
        <h1 style={{ margin: 0, fontSize: 18 }}>监控看板</h1>
        <span style={{ fontSize: 12 }}>
          {monitor.connected
            ? <span style={{ color: 'green' }}>● 行情已连接</span>
            : <span style={{ color: '#aaa' }}>○ 行情未连接</span>}
        </span>
        <span style={{ fontSize: 12, color: '#666', fontFamily: 'monospace' }}>
          🕐 市场时间 {monitor.market_time || '—'}
        </span>
        <span style={{ fontSize: 12, color: '#888' }}>
          tick {monitor.tick_count.toLocaleString()}
        </span>
        <span style={{ fontSize: 12 }}>
          {sectorConnected
            ? <span style={{ color: '#2980b9' }}>● 题材已连接</span>
            : <span style={{ color: '#aaa' }}>○ 题材未连接</span>}
        </span>
      </div>

      {/* 行情模式切换条（实时/回放，统一控制，issue #31） */}
      <QuoteModeBar />

      {/* Tab 切换 */}
      <div style={{ display: 'flex', borderBottom: '1px solid #ddd', marginBottom: 20, gap: 4 }}>
        <button style={tabStyle('market')}  onClick={() => setActiveTab('market')}>市场列表</button>
        <button style={tabStyle('sector')}  onClick={() => setActiveTab('sector')}>
          题材指数 {sectorConnected ? `(${sortedIndices.filter(i=>i.active).length})` : ''}
        </button>
        <button style={tabStyle('alerts')}  onClick={() => setActiveTab('alerts')}>
          打板提示 {alerts.length > 0 ? `(${alerts.length})` : ''}
        </button>
      </div>

      {/* ── Tab: 市场列表 ── */}
      {activeTab === 'market' && (
        <MarketTables />
      )}

      {/* ── Tab: 题材指数 ── */}
      {activeTab === 'sector' && (
        <section>
          <p style={{ color: '#888', fontSize: 13, marginBottom: 12 }}>
            {sortedIndices.length === 0
              ? '等待数据（仅交易时段有实时更新）'
              : `活跃 ${sortedIndices.filter(i => i.active).length} / 共 ${sortedIndices.length} 个`}
          </p>
          <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8 }}>
            {sortedIndices.slice(0, 50).map(idx => (
              <div key={idx.ts_code} style={{
                border: '1px solid #ddd', borderRadius: 6,
                padding: '6px 10px', minWidth: 130,
                background: idx.active ? '#fff' : '#f9f9f9',
                opacity: idx.active ? 1 : 0.6,
              }}>
                <div style={{ fontSize: 13, fontWeight: 'bold', marginBottom: 2 }}>{idx.name}</div>
                <div style={{ color: pctColor(idx.pct_chg), fontSize: 15 }}>
                  {idx.pct_chg > 0 ? '+' : ''}{idx.pct_chg.toFixed(2)}%
                </div>
                <div style={{ fontSize: 11, color: '#888' }}>
                  {idx.active_n}/{idx.member_n} 只
                </div>
              </div>
            ))}
          </div>
        </section>
      )}

      {/* ── Tab: 打板提示 ── */}
      {activeTab === 'alerts' && (
        <section>
          <div style={{ display: 'flex', gap: 24 }}>
            {(['pct_change_8', 'open_board', 'consecutive_board'] as const).map(k => {
              const items = alerts.filter(a => a.kind === k);
              return (
                <div key={k} style={{ flex: 1, minWidth: 200 }}>
                  <h3 style={{ fontSize: 14, marginBottom: 8 }}>
                    {KIND_LABEL[k]}（{items.length}）
                  </h3>
                  {items.length === 0
                    ? <p style={{ color: '#aaa', fontSize: 13 }}>暂无</p>
                    : items.map((a, i) => (
                      <div key={`${a.code}-${i}`} style={{
                        padding: '4px 0', borderBottom: '1px solid #eee', fontSize: 13,
                      }}>
                        <span style={{ color: '#c0392b', fontWeight: 'bold' }}>{a.code}</span>
                        &nbsp;{a.price.toFixed(2)}&nbsp;
                        <span style={{ color: '#c0392b' }}>{(a.pct * 100).toFixed(1)}%</span>
                        {a.kind === 'consecutive_board' && (
                          <span style={{ color: '#e67e22' }}>&nbsp;{a.limit_times}板</span>
                        )}
                        <span style={{ color: '#aaa', fontSize: 11 }}>&nbsp;{a.time}</span>
                      </div>
                    ))
                  }
                </div>
              );
            })}
          </div>

          {/* 订阅管理（折叠在最下面） */}
          <details style={{ marginTop: 24 }}>
            <summary style={{ cursor: 'pointer', color: '#888', fontSize: 13 }}>订阅管理</summary>
            <div style={{ marginTop: 8 }}>
              <button onClick={async () => {
                await authFetch('/subscriptions', {
                  method: 'POST',
                  headers: { 'Content-Type': 'application/json' },
                  body: JSON.stringify({
                    name: '默认订阅',
                    filter: { signal_ids: ['pct_change', 'turnover_norm'], min_score: 0.05 },
                  }),
                });
                await refreshSubs();
              }}>创建订阅</button>
              <button onClick={refreshSubs} style={{ marginLeft: 8 }}>刷新</button>
              <ul style={{ fontSize: 13 }}>
                {subs.map(s => (
                  <li key={s.id}>{s.name} — {s.filter.signal_ids?.join(',') || '全部'}</li>
                ))}
              </ul>
            </div>
          </details>
        </section>
      )}
    </main>
  );
}
