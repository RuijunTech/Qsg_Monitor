'use client';

import {
  METRIC_LABELS,
  STATUS_LABELS,
  type RuntimeOverview,
  type RuntimeState,
  type TaskDetail,
  type ValidationMetric,
} from '../../lib/scoringTypes';

function badge(status: string): string {
  switch (status) {
    case 'PASS':
    case 'SUCCEEDED':
      return '#15803d';
    case 'FAIL':
    case 'FAILED':
      return '#b91c1c';
    case 'READY_TO_SWITCH':
      return '#b45309';
    default:
      return '#334155';
  }
}

function age(iso?: string | null): string {
  if (!iso) return '—';
  const ms = Date.now() - new Date(iso).getTime();
  if (!Number.isFinite(ms)) return '—';
  if (ms < 1000) return '<1s';
  if (ms < 60_000) return `${Math.round(ms / 1000)}s`;
  if (ms < 3_600_000) return `${Math.round(ms / 60_000)}m`;
  return `${Math.round(ms / 3_600_000)}h`;
}

function duration(ms?: number | null): string {
  if (ms == null) return '—';
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

function size(bytes?: number | null): string {
  if (bytes == null) return '—';
  return `${(bytes / 1024 / 1024).toFixed(1)}MB`;
}

export default function StatusPanel({
  state,
  runtime,
  task,
  validation,
}: {
  state: RuntimeState | null;
  runtime: RuntimeOverview | null;
  task: TaskDetail | null;
  validation: ValidationMetric[];
}) {
  return (
    <section style={{ display: 'grid', gap: 16 }}>
      <div style={{ border: '1px solid #ddd', borderRadius: 8, padding: 16 }}>
        <h3 style={{ marginTop: 0 }}>运行状态</h3>
        {!state && <p style={{ color: '#666' }}>加载中…</p>}
        {state && (
          <table style={{ fontSize: 13, borderCollapse: 'collapse' }}>
            <tbody>
              {[
                ['状态', state.state],
                ['正式版本', state.actual_release_id ?? '—'],
                ['目标版本', state.desired_release_id ?? '—'],
                ['候选版本', state.candidate_release_id ?? '—'],
                ['activation_seq', String(state.activation_seq)],
                ['正式因子段', state.active_factor_segment ?? '—'],
                ['正式分数段', state.active_score_segment ?? '—'],
              ].map(([k, v]) => (
                <tr key={k}>
                  <td style={{ color: '#666', padding: '2px 12px 2px 0' }}>{k}</td>
                  <td style={{ fontFamily: 'monospace' }}>{v}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </div>

      {runtime && (
        <div style={{ border: '1px solid #ddd', borderRadius: 8, padding: 16 }}>
          <h3 style={{ marginTop: 0 }}>进程与共享内存</h3>
          <p style={{ fontSize: 12, color: '#666', marginTop: 0 }}>
            {runtime.supervisor.available
              ? `supervisor 在线 · ${runtime.generated_at}`
              : `supervisor 不可达${runtime.supervisor.error ? `：${runtime.supervisor.error}` : ''}`}
          </p>
          {runtime.instances.length > 0 && (
            <>
              <strong style={{ fontSize: 13 }}>受管实例（控制库）</strong>
              <table style={{ fontSize: 12, borderCollapse: 'collapse', marginBottom: 12 }}>
                <thead>
                  <tr style={{ textAlign: 'left', color: '#666' }}>
                    <th>实例</th>
                    <th>角色</th>
                    <th>类型</th>
                    <th>PID</th>
                    <th>状态</th>
                    <th>心跳</th>
                  </tr>
                </thead>
                <tbody>
                  {runtime.instances.map((i) => (
                    <tr key={i.runtime_id}>
                      <td style={{ fontFamily: 'monospace' }}>{i.runtime_id}</td>
                      <td>{i.role}</td>
                      <td>{i.process_type}</td>
                      <td>{i.pid ?? '—'}</td>
                      <td style={{ color: i.stale ? '#b91c1c' : undefined }}>
                        {i.status}
                        {i.stale ? ' · 心跳过期' : ''}
                      </td>
                      <td>{duration(i.heartbeat_age_ms)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </>
          )}

          {runtime.supervisor.available && (
            <table style={{ fontSize: 12, borderCollapse: 'collapse', marginBottom: 12 }}>
              <thead>
                <tr style={{ textAlign: 'left', color: '#666' }}>
                  <th>进程</th>
                  <th>角色</th>
                  <th>PID</th>
                  <th>状态</th>
                  <th>心跳</th>
                </tr>
              </thead>
              <tbody>
                {runtime.supervisor.processes.map((p) => (
                  <tr key={p.name}>
                    <td style={{ fontFamily: 'monospace' }}>{p.name}</td>
                    <td>{p.status}</td>
                    <td>{p.pid}</td>
                    <td>{p.restart_count != null ? `重启 ${p.restart_count}` : '—'}</td>
                    <td>{age(p.last_heartbeat_at)}</td>
                  </tr>
                ))}
                {runtime.supervisor.processes.length === 0 && (
                  <tr>
                    <td colSpan={5} style={{ color: '#666' }}>
                      当前无受管进程
                    </td>
                  </tr>
                )}
              </tbody>
            </table>
          )}

          <strong style={{ fontSize: 13 }}>分数段新鲜度</strong>
          <div style={{ fontSize: 11, color: '#666', marginBottom: 4 }}>
            只统计正式/候选段的最后写入时间；已轮转的旧段不再写入，故显示 —。
          </div>
          <table style={{ fontSize: 12, borderCollapse: 'collapse', width: '100%' }}>
            <thead>
              <tr style={{ textAlign: 'left', color: '#666' }}>
                <th>段</th>
                <th>角色</th>
                <th>状态</th>
                <th>大小</th>
                <th>mtime 年龄</th>
              </tr>
            </thead>
            <tbody>
              {runtime.segments.map((s) => (
                <tr
                  key={s.segment_id}
                  style={{
                    background: s.active ? '#ecfdf5' : s.candidate ? '#fffbeb' : undefined,
                  }}
                >
                  <td style={{ fontFamily: 'monospace' }}>
                    {s.shared_memory_name}
                    {s.active ? ' · 正式' : ''}
                    {s.candidate ? ' · 候选' : ''}
                  </td>
                  <td>{s.role}</td>
                  <td>{s.status}</td>
                  <td>{size(s.size_bytes)}</td>
                  <td style={{ color: s.stale ? '#b91c1c' : undefined }}>
                    {s.active || s.candidate ? duration(s.mtime_age_ms) : '—'}
                  </td>
                </tr>
              ))}
              {runtime.segments.length === 0 && (
                <tr>
                  <td colSpan={5} style={{ color: '#666' }}>
                    暂无分数段记录
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
      )}

      {task && (
        <div style={{ border: '1px solid #ddd', borderRadius: 8, padding: 16 }}>
          <h3 style={{ marginTop: 0 }}>
            当前任务{' '}
            <span style={{ color: badge(task.status), fontSize: 14 }}>
              {STATUS_LABELS[task.status] ?? task.status}
            </span>
          </h3>
          <div style={{ fontFamily: 'monospace', fontSize: 12, color: '#555' }}>
            {task.task_id} · {task.operation} · {task.created_by}
          </div>
          <ol style={{ fontSize: 13, paddingLeft: 20 }}>
            {task.steps.map((step) => (
              <li key={step.step_name} style={{ marginBottom: 2 }}>
                <span style={{ color: badge(step.status) }}>{step.status}</span>{' '}
                {step.step_name}
                {step.attempt_count > 1 ? ` · 第 ${step.attempt_count} 次` : ''}
                {step.error ? <span style={{ color: '#b91c1c' }}> · {step.error}</span> : null}
              </li>
            ))}
          </ol>
        </div>
      )}

      {validation.length > 0 && (
        <div style={{ border: '1px solid #ddd', borderRadius: 8, padding: 16 }}>
          <h3 style={{ marginTop: 0 }}>验证指标</h3>
          <table style={{ fontSize: 13, borderCollapse: 'collapse', width: '100%' }}>
            <thead>
              <tr style={{ textAlign: 'left', color: '#666' }}>
                <th>指标</th>
                <th>实际</th>
                <th>阈值</th>
                <th>结果</th>
              </tr>
            </thead>
            <tbody>
              {validation.map((m) => (
                <tr key={`${m.metric_name}-${m.observed_at}`}>
                  <td>{METRIC_LABELS[m.metric_name] ?? m.metric_name}</td>
                  <td>{m.actual_value ?? '—'}</td>
                  <td>{m.threshold_value ?? '—'}</td>
                  <td style={{ color: badge(m.status) }}>{m.status}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
