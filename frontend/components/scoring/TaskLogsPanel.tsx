'use client';

import { useEffect, useState } from 'react';

import { scoringApi } from '../../lib/scoringApi';
import { LOG_LEVELS, type LogLevel, type TaskLogPage } from '../../lib/scoringTypes';

const PAGE_SIZE = 20;

/** 任务日志：级别过滤 + 稳定分页（P5-06）。 */
export default function TaskLogsPanel({
  taskId,
  refreshKey,
}: {
  taskId: string | null;
  refreshKey?: string | null;
}) {
  const [level, setLevel] = useState<LogLevel>('ALL');
  const [offset, setOffset] = useState(0);
  const [page, setPage] = useState<TaskLogPage | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    if (!taskId) {
      setPage(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    scoringApi
      .getTaskLogs(taskId, {
        limit: PAGE_SIZE,
        offset,
        level: level === 'ALL' ? undefined : level,
      })
      .then((result) => {
        if (!cancelled) {
          setPage(result);
          setError(null);
        }
      })
      .catch((err) => {
        if (!cancelled) setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [taskId, level, offset, refreshKey]);

  if (!taskId) return null;

  const total = page?.total ?? 0;
  const canPrev = offset > 0;
  const canNext = offset + PAGE_SIZE < total;

  return (
    <section style={{ border: '1px solid #ddd', borderRadius: 8, padding: 16 }}>
      <h3 style={{ marginTop: 0 }}>任务日志</h3>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', marginBottom: 8 }}>
        <label style={{ fontSize: 13 }}>
          级别{' '}
          <select
            value={level}
            onChange={(e) => {
              setLevel(e.target.value as LogLevel);
              setOffset(0);
            }}
          >
            {LOG_LEVELS.map((item) => (
              <option key={item} value={item}>
                {item}
              </option>
            ))}
          </select>
        </label>
        <span style={{ fontSize: 12, color: '#666' }}>
          {loading ? '加载中…' : `共 ${total} 条`}
        </span>
        <button disabled={!canPrev || loading} onClick={() => setOffset(Math.max(0, offset - PAGE_SIZE))}>
          上一页
        </button>
        <button disabled={!canNext || loading} onClick={() => setOffset(offset + PAGE_SIZE)}>
          下一页
        </button>
      </div>
      {error && <p style={{ color: '#b91c1c', fontSize: 13 }}>{error}</p>}
      <pre style={{ fontSize: 12, whiteSpace: 'pre-wrap', margin: 0, maxHeight: 360, overflow: 'auto' }}>
        {(page?.items ?? [])
          .map(
            (l) =>
              `${l.created_at} [${l.level}] ${l.event_type} ${l.message}${
                l.details ? ` ${JSON.stringify(l.details)}` : ''
              }`,
          )
          .join('\n') || '（无日志）'}
      </pre>
    </section>
  );
}
