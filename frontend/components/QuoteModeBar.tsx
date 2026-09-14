'use client';

import { useCallback, useEffect, useRef, useState } from 'react';
import { authFetch } from '@/lib/authClient';

// 后端 /quote/mode 返回结构
interface QuoteMode {
  mode: string;          // live | replay | unknown
  date: string;
  speed: number;
  csv_path: string;
  data_type?: string;    // "full" | "limit_only" | "test" | "missing" | "live"
  running: boolean;
  paused: boolean;
  seeking: boolean;
  latest_tick_time: string;  // 最新 tick 交易所时间（回放当前时间）
  available_dates: string[];
}

const SPEED_OPTIONS = [
  { label: '极速', value: 0 },
  { label: '1x', value: 1 },
  { label: '2x', value: 2 },
  { label: '4x', value: 4 },
  { label: '5x', value: 5 },
  { label: '10x', value: 10 },
  { label: '100x', value: 100 },
];

/** 行情模式切换条：实时 / 回放（日期 + 加速倍率），运行时热切换（issue #31）。 */
export default function QuoteModeBar() {
  // 从 localStorage 恢复状态
  const [state, setState] = useState<QuoteMode | null>(() => {
    if (typeof window === 'undefined') return null;
    try {
      const saved = localStorage.getItem('quote_mode_state');
      return saved ? JSON.parse(saved) : null;
    } catch {
      return null;
    }
  });
  
  const [date, setDate] = useState(() => {
    if (typeof window === 'undefined') return '';
    return localStorage.getItem('quote_mode_date') || '';
  });
  
  const [speed, setSpeed] = useState(() => {
    if (typeof window === 'undefined') return 0;
    const saved = localStorage.getItem('quote_mode_speed');
    return saved ? Number(saved) : 0;
  });
  
  const [seekTime, setSeekTime] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const isFirstLoadRef = useRef(true);

  const load = useCallback(async () => {
    try {
      const resp = await authFetch('/quote/mode');
      if (!resp.ok) return;
      const data: QuoteMode = await resp.json();
      setState(data);
      
      // 保存到 localStorage
      if (typeof window !== 'undefined') {
        localStorage.setItem('quote_mode_state', JSON.stringify(data));
      }
      
      // date 回退到 available_dates 内存在的日期（localStorage 可能存旧日期，如已清理的 20260911）
      setDate(prev => {
        if (prev && data.available_dates.includes(prev)) return prev;
        return data.available_dates[0] ?? '';
      });
      // 只在首次加载时同步 speed，后续轮询不覆盖用户选择（fix #47）
      if (data.mode === 'replay' && isFirstLoadRef.current) {
        setSpeed(data.speed);
        isFirstLoadRef.current = false;
      }
    } catch {
      /* 忽略：后端未就绪时静默 */
    }
  }, []);

  // 初次加载 + 定时轮询（让“回放当前时间”随 最新 tick 推进）
  useEffect(() => {
    load();
    const t = setInterval(load, 2000);
    return () => clearInterval(t);
  }, [load]);
  
  // 保存 date 和 speed 到 localStorage
  useEffect(() => {
    if (typeof window !== 'undefined' && date) {
      localStorage.setItem('quote_mode_date', date);
    }
  }, [date]);
  
  useEffect(() => {
    if (typeof window !== 'undefined') {
      localStorage.setItem('quote_mode_speed', String(speed));
    }
  }, [speed]);

  async function post(path: string, body?: object) {
    setBusy(true);
    setError('');
    try {
      const resp = await authFetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: body ? JSON.stringify(body) : undefined,
      });
      if (!resp.ok) {
        const detail = await resp.json().catch(() => ({}));
        setError(detail.detail || `操作失败 (${resp.status})`);
        return;
      }
      setState(await resp.json());
    } catch (e) {
      setError(String(e));
    } finally {
      setBusy(false);
    }
  }

  function switchMode(mode: 'live' | 'replay') {
    return post('/quote/mode', mode === 'replay' ? { mode, date, speed } : { mode });
  }

  const isReplay = state?.mode === 'replay';
  const paused = state?.paused === true;
  const seeking = state?.seeking === true;
  // 回放当前时间 = 最新 tick 交易所时间（去掉毫秒）
  const tickTime = (state?.latest_tick_time || '').split('.')[0];
  const badge = state?.mode === 'live'
    ? <span style={{ color: '#27ae60', fontWeight: 'bold' }}>● 实时</span>
    : isReplay
      ? <span style={{ color: '#e67e22', fontWeight: 'bold' }}>
          ● 回放 {state?.date} {state?.speed ? `${state.speed}x` : '极速'}
          {seeking ? ' · 快进中' : paused ? ' · 已暂停' : ''}
        </span>
      : <span style={{ color: '#aaa' }}>○ 未就绪</span>;

  return (
    <div style={{
      display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap',
      padding: '8px 12px', background: '#f7f9fb', border: '1px solid #e3e8ee',
      borderRadius: 6, marginBottom: 16, fontSize: 13,
    }}>
      <span style={{ fontWeight: 'bold', color: '#555' }}>行情模式</span>
      {badge}
      {isReplay && (
        <span style={{
          display: 'inline-flex', alignItems: 'center', gap: 4,
          padding: '2px 8px', background: '#fff4e6', border: '1px solid #ffd8a8',
          borderRadius: 4, color: '#d9480f', fontFamily: 'monospace', fontWeight: 'bold',
        }}>
          回放当前时间 {tickTime || '—'}
        </span>
      )}
      <span style={{ width: 1, height: 18, background: '#ddd' }} />

      <button
        onClick={() => switchMode('live')}
        disabled={busy}
        style={btnStyle(state?.mode === 'live')}
      >实时</button>

      <select value={date} onChange={(e) => setDate(e.target.value)} style={selStyle}>
        {(state?.available_dates ?? []).length === 0 && <option value="">无回放数据</option>}
        {(state?.available_dates ?? []).map(d => <option key={d} value={d}>{d}</option>)}
      </select>

      <select value={speed} onChange={(e) => setSpeed(Number(e.target.value))} style={selStyle}>
        {SPEED_OPTIONS.map(o => <option key={o.value} value={o.value}>{o.label}</option>)}
      </select>

      <button
        onClick={() => switchMode('replay')}
        disabled={busy || !date}
        style={btnStyle(isReplay)}
      >回放此日</button>

      {isReplay && (
        <>
          <span style={{ width: 1, height: 18, background: '#ddd' }} />
          
          {/* 数据源显示 */}
          <div style={{ display: 'flex', flexDirection: 'column', gap: 2, fontSize: 11 }}>
            <div style={{ color: '#666' }}>
              数据源: {state?.csv_path ? state.csv_path.split('/').pop() : '-'}
            </div>
            {state?.data_type === 'limit_only' && (
              <div style={{ color: '#d9480f', fontWeight: 'bold' }}>
                ⚠️ 降级模式（仅涨停股票）
              </div>
            )}
            {state?.data_type === 'test' && (
              <div style={{ color: '#f59f00', fontWeight: 'bold' }}>
                ⚠️ 测试数据（前10万条）
              </div>
            )}
          </div>
          
          <span style={{ width: 1, height: 18, background: '#ddd' }} />
          {paused
            ? <button onClick={() => post('/quote/resume')} disabled={busy} style={btnStyle(false)}>▶ 继续</button>
            : <button onClick={() => post('/quote/pause')} disabled={busy} style={btnStyle(false)}>∣∣ 暂停</button>}
          <input
            type="text"
            value={seekTime}
            onChange={(e) => setSeekTime(e.target.value)}
            placeholder="HH:MM"
            style={{ ...selStyle, width: 70, fontFamily: 'monospace' }}
          />
          <button
            onClick={() => post('/quote/seek', { time: seekTime })}
            disabled={busy || !seekTime}
            style={btnStyle(false)}
            title="极速回放到此时刻后暂停"
          >⏩ 快进至</button>
        </>
      )}

      {busy && <span style={{ color: '#888' }}>处理中…</span>}
      {error && <span style={{ color: '#c0392b' }}>{error}</span>}
    </div>
  );
}

const btnStyle = (active: boolean): React.CSSProperties => ({
  padding: '4px 12px', cursor: 'pointer', fontSize: 13,
  border: '1px solid', borderColor: active ? '#2980b9' : '#ccc',
  color: active ? '#fff' : '#333', background: active ? '#2980b9' : '#fff',
  borderRadius: 4,
});

const selStyle: React.CSSProperties = {
  padding: '4px 6px', fontSize: 13, border: '1px solid #ccc', borderRadius: 4,
};
