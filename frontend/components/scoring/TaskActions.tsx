'use client';

import { useState } from 'react';

import { scoringApi } from '../../lib/scoringApi';
import { TERMINAL_STATUSES, type TaskDetail } from '../../lib/scoringTypes';

/** 结束观察 / 确认切换 / 取消 / 重试（P5-07）。 */
export default function TaskActions({
  task,
  onChanged,
}: {
  task: TaskDetail | null;
  onChanged: () => void;
}) {
  const [busy, setBusy] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  if (!task) return null;

  const terminal = TERMINAL_STATUSES.includes(task.status);

  async function run(
    label: string,
    action: () => Promise<unknown>,
    confirmText?: string,
  ) {
    if (confirmText && !window.confirm(confirmText)) return;
    setBusy(label);
    setError(null);
    setMessage(null);
    try {
      await action();
      setMessage(`${label}成功`);
      onChanged();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusy(null);
    }
  }

  const canFinish = task.status === 'VERIFYING';
  const canConfirm = task.status === 'READY_TO_SWITCH';
  // SWITCHING 是原子事务，后端会拒绝取消（409），这里直接禁用；
  // READY_TO_SWITCH 允许“放弃候选”（后端 cancel 会停候选链 + purge 候选段，主链不动）。
  const canCancel = !terminal && task.status !== 'SWITCHING';
  const discarding = task.status === 'READY_TO_SWITCH';
  const canRetry = task.status === 'FAILED' || task.status === 'INTERRUPTED';

  return (
    <section style={{ border: '1px solid #ddd', borderRadius: 8, padding: 16 }}>
      <h3 style={{ marginTop: 0 }}>操作</h3>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
        <button
          disabled={!canFinish || busy !== null}
          onClick={() =>
            run('结束观察', () => scoringApi.finishObservation(task.task_id))
          }
        >
          结束观察
        </button>
        <button
          disabled={!canConfirm || busy !== null}
          onClick={() =>
            run(
              '确认切换',
              () => scoringApi.confirm(task.task_id),
              '确认把候选版本切为正式版本？消费者会立即切换分数段。',
            )
          }
        >
          确认切换
        </button>
        <button
          disabled={!canCancel || busy !== null}
          onClick={() =>
            run(
              discarding ? '放弃候选' : '取消任务',
              () => scoringApi.cancel(task.task_id),
              discarding
                ? '放弃该候选？候选进程会被停止，候选段会被清理，现役正式链不受影响。'
                : '取消当前任务？候选进程会被停止。',
            )
          }
        >
          {discarding ? '放弃候选' : '取消'}
        </button>
        <button
          disabled={!canRetry || busy !== null}
          onClick={() =>
            run('重试', () => scoringApi.retry(task.task_id), '从失败步骤重试？')
          }
        >
          重试
        </button>
      </div>
      {terminal && <p style={{ color: '#666', fontSize: 13 }}>任务已结束，无可执行操作。</p>}
      {message && <p style={{ color: '#15803d', fontSize: 13 }}>{message}</p>}
      {error && <p style={{ color: '#b91c1c', fontSize: 13 }}>{error}</p>}
    </section>
  );
}
