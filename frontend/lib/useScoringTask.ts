'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

import { scoringApi } from './scoringApi';
import {
  TERMINAL_STATUSES,
  type RuntimeOverview,
  type RuntimeState,
  type TaskDetail,
  type ValidationMetric,
} from './scoringTypes';

const POLL_MS = 2000;
const MAX_BACKOFF_MS = 15000;

/** 轮询任务/状态；终态或隐藏页面时停止，失败指数退避。 */
export function useScoringTask(taskId?: string | null) {
  const [task, setTask] = useState<TaskDetail | null>(null);
  const [state, setState] = useState<RuntimeState | null>(null);
  const [runtime, setRuntime] = useState<RuntimeOverview | null>(null);
  const [validation, setValidation] = useState<ValidationMetric[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const delay = useRef(POLL_MS);

  const clearTimer = () => {
    if (timer.current) {
      clearTimeout(timer.current);
      timer.current = null;
    }
  };

  const refresh = useCallback(async () => {
    try {
      const runtimeState = await scoringApi.getState();
      setState(runtimeState);
      try {
        setRuntime(await scoringApi.getRuntime());
      } catch {
        // 观测面板是增强信息；控制面主流程不因 supervisor 不可达而失败。
        setRuntime(null);
      }
      if (taskId) {
        const detail = await scoringApi.getTask(taskId);
        setTask(detail);
        setValidation(await scoringApi.getValidation(taskId));
      }
      setError(null);
      delay.current = POLL_MS;
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
      delay.current = Math.min(delay.current * 2, MAX_BACKOFF_MS);
    } finally {
      setLoading(false);
    }
  }, [taskId]);

  useEffect(() => {
    setLoading(true);
    void refresh();
    const terminal = task ? TERMINAL_STATUSES.includes(task.status) : false;
    if (terminal) return clearTimer;
    let cancelled = false;
    const schedule = () => {
      if (cancelled) return;
      timer.current = setTimeout(async () => {
        await refresh();
        if (!cancelled) schedule();
      }, delay.current);
    };
    schedule();
    const onVisibility = () => {
      if (document.visibilityState === 'visible') void refresh();
    };
    document.addEventListener('visibilitychange', onVisibility);
    return () => {
      cancelled = true;
      clearTimer();
      document.removeEventListener('visibilitychange', onVisibility);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [taskId, refresh, task?.status]);

  return { task, state, runtime, validation, error, loading, refresh };
}
