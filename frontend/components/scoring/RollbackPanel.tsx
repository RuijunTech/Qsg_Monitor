'use client';

import { useEffect, useState } from 'react';

import { scoringApi } from '../../lib/scoringApi';
import type { ReleaseInfo, RuntimeState } from '../../lib/scoringTypes';

/** 回滚：选历史版本，可选快速通道（跳过观察窗口，仍需健康检查）。 */
export default function RollbackPanel({
  state,
  onCreated,
}: {
  state: RuntimeState | null;
  onCreated: (taskId: string) => void;
}) {
  const [releases, setReleases] = useState<ReleaseInfo[]>([]);
  const [target, setTarget] = useState('');
  const [skip, setSkip] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    scoringApi
      .listReleases(200)
      .then(setReleases)
      .catch((err) => setError(err instanceof Error ? err.message : String(err)));
  }, []);

  // 默认选中上一个正式版本；用户手动选择后不再覆盖。
  useEffect(() => {
    const previous = state?.previous_release_id;
    if (target || !previous || previous === state?.actual_release_id) return;
    const candidate = releases.find((r) => r.release_id === previous);
    if (!candidate || candidate.status !== 'READY') return;
    setTarget(previous);
  }, [releases, state?.actual_release_id, state?.previous_release_id, target]);

  function unavailableReason(release: ReleaseInfo): string | null {
    if (release.release_id === state?.actual_release_id) return '当前正式版本';
    if (release.status !== 'READY') return `状态 ${release.status}`;
    return null;
  }

  async function submit() {
    if (!target) return;
    if (!window.confirm(`确认回滚到 ${target}？将创建回滚任务。`)) return;
    setBusy(true);
    setError(null);
    try {
      const created = await scoringApi.rollback(target, skip);
      setTarget('');
      onCreated(created.task_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(false);
    }
  }

  const selected = releases.find((r) => r.release_id === target);
  const selectedUnavailable = selected ? unavailableReason(selected) : null;

  return (
    <section style={{ border: '1px solid #ddd', borderRadius: 8, padding: 16 }}>
      <h3 style={{ marginTop: 0 }}>回滚</h3>
      <p style={{ fontSize: 13, color: '#666' }}>
        回滚同样走完整验证；勾选快速通道可跳过观察窗口（仍需 5 分钟健康检查与人工确认）。
      </p>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <select value={target} onChange={(e) => setTarget(e.target.value)}>
          <option value="">选择目标版本</option>
          {releases.map((r) => {
            const reason = unavailableReason(r);
            const isPrevious = r.release_id === state?.previous_release_id;
            return (
              <option key={r.release_id} value={r.release_id} disabled={reason !== null}>
                {r.release_id.slice(0, 8)} · {r.created_at}
                {isPrevious ? '（上一正式）' : ''}
                {reason ? ` · 不可用：${reason}` : ''}
              </option>
            );
          })}
        </select>
        <label style={{ fontSize: 13 }}>
          <input type="checkbox" checked={skip} onChange={(e) => setSkip(e.target.checked)} />{' '}
          快速通道
        </label>
        <button
          disabled={!target || busy || selectedUnavailable !== null}
          onClick={() => void submit()}
        >
          创建回滚任务
        </button>
      </div>
      {error && <p style={{ color: '#b91c1c', fontSize: 13 }}>{error}</p>}
    </section>
  );
}
