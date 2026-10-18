'use client';

import { useCallback, useEffect, useState } from 'react';

import RollbackPanel from '../../../components/scoring/RollbackPanel';
import StatusPanel from '../../../components/scoring/StatusPanel';
import TaskActions from '../../../components/scoring/TaskActions';
import TaskLogsPanel from '../../../components/scoring/TaskLogsPanel';
import UploadPanel from '../../../components/scoring/UploadPanel';
import { ensureFreshToken, redirectToLogin } from '../../../lib/authClient';
import { scoringApi } from '../../../lib/scoringApi';
import { useScoringTask } from '../../../lib/useScoringTask';

const TASK_KEY = 'scoring_task_id';

/** 打分版本切换控制台骨架（P5-04 ~ P5-08）。 */
export default function ScoringAdminPage() {
  const [taskId, setTaskId] = useState<string | null>(null);
  const [ready, setReady] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  const [creating, setCreating] = useState(false);

  // 先静默续期（或确认登录态），再开始轮询；续期失败才带 next 跳登录。
  useEffect(() => {
    let alive = true;
    void (async () => {
      const ok = await ensureFreshToken();
      if (!alive) return;
      if (!ok) {
        redirectToLogin();
        return;
      }
      setTaskId(sessionStorage.getItem(TASK_KEY));
      setReady(true);
    })();
    return () => {
      alive = false;
    };
  }, []);

  const { task, state, runtime, validation, error, refresh } = useScoringTask(taskId, ready);

  const selectTask = useCallback((id: string) => {
    sessionStorage.setItem(TASK_KEY, id);
    setTaskId(id);
  }, []);

  const createTask = useCallback(
    async (factorSessionId?: string, scoreSessionId?: string) => {
      setCreating(true);
      setCreateError(null);
      try {
        const created = await scoringApi.createUpgradeTask(factorSessionId, scoreSessionId);
        selectTask(created.task_id);
      } catch (err) {
        setCreateError(err instanceof Error ? err.message : String(err));
      } finally {
        setCreating(false);
      }
    },
    [selectTask],
  );

  return (
    <main style={{ maxWidth: 1080, margin: '0 auto', padding: 24 }}>
      <h1>打分版本切换</h1>
      <p style={{ color: '#666', fontSize: 14 }}>
        上传构件 → 创建升级任务 → 观察候选 → 确认切换。候选链路与正式链路隔离，切换是原子事务。
      </p>

      {error && (
        <p style={{ background: '#fef2f2', color: '#b91c1c', padding: 8, borderRadius: 4 }}>
          {error}
        </p>
      )}

      <div style={{ display: 'grid', gap: 16 }}>
        <UploadPanel onCreated={(f, s) => void createTask(f, s)} creating={creating} />
        {creating && <p style={{ fontSize: 13 }}>正在创建任务…</p>}
        {createError && <p style={{ color: '#b91c1c', fontSize: 13 }}>{createError}</p>}

        <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
          <label htmlFor="task-id" style={{ fontSize: 13 }}>
            任务 ID
          </label>
          <input
            id="task-id"
            defaultValue={taskId ?? ''}
            onBlur={(e) => e.target.value && selectTask(e.target.value.trim())}
            placeholder="粘贴 task_id 查看"
            style={{ flex: 1, fontFamily: 'monospace', padding: 6 }}
          />
          <button onClick={() => void refresh()}>刷新</button>
        </div>

        <StatusPanel state={state} runtime={runtime} task={task} validation={validation} />
        <TaskActions task={task} onChanged={() => void refresh()} />
        <RollbackPanel state={state} onCreated={selectTask} />
        <TaskLogsPanel taskId={taskId} refreshKey={task?.updated_at} />
      </div>
    </main>
  );
}
