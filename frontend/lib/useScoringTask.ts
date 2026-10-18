'use client';

import { useCallback, useEffect, useRef, useState } from 'react';

import { scoringApi, ScoringApiError } from './scoringApi';
import {
  TERMINAL_STATUSES,
  type RuntimeOverview,
  type RuntimeState,
  type TaskDetail,
  type ValidationMetric,
} from './scoringTypes';

const POLL_MS = 2000;
const MAX_BACKOFF_MS = 15000;
/** 任务已终态但仍有步骤未收尾时，最多再补轮询几次（秒级收尾窗口）。 */
const SETTLE_MAX_POLLS = 5;
const TERMINAL_STEP_STATUSES = new Set(['SUCCEEDED', 'FAILED', 'CANCELLED', 'SKIPPED']);

/** 轮询任务/状态；终态或隐藏页面时停止，失败指数退避。 */
export function useScoringTask(taskId?: string | null, enabled = true) {
  const [task, setTask] = useState<TaskDetail | null>(null);
  const [state, setState] = useState<RuntimeState | null>(null);
  const [runtime, setRuntime] = useState<RuntimeOverview | null>(null);
  const [validation, setValidation] = useState<ValidationMetric[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null);
  const delay = useRef(POLL_MS);
  // 轮询停止条件由数据决定（而不是渲染时序）：任务终态且所有步骤都收尾。
  const stop = useRef(false);
  const settlePolls = useRef(0);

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
        // 终态下仍可能有步骤正在收尾（wait_confirmation / cleanup_old_runtime 由
        // 确认事务收口，比任务状态晚一拍）；继续轮询直到步骤全部结束，避免把
        // “已生效但某步还在 RUNNING”的中间态冻结在页面上。
        if (!TERMINAL_STATUSES.includes(detail.status)) {
          settlePolls.current = 0;
          stop.current = false;
        } else if (detail.steps.every((s) => TERMINAL_STEP_STATUSES.has(s.status))) {
          stop.current = true;
        } else {
          settlePolls.current += 1;
          stop.current = settlePolls.current > SETTLE_MAX_POLLS;
        }
      }
      setError(null);
      delay.current = POLL_MS;
    } catch (err) {
      if (err instanceof ScoringApiError && err.status === 401) {
        // authFetch 已触发“带 next 跳登录”；停止轮询，避免把 401 文案刷在页面上。
        stop.current = true;
        return;
      }
      setError(err instanceof Error ? err.message : String(err));
      delay.current = Math.min(delay.current * 2, MAX_BACKOFF_MS);
    } finally {
      setLoading(false);
    }
  }, [taskId]);

  useEffect(() => {
    if (!enabled) return;
    setLoading(true);
    stop.current = false;
    settlePolls.current = 0;
    void refresh();
    let cancelled = false;
    const schedule = () => {
      if (cancelled || stop.current) return;
      timer.current = setTimeout(async () => {
        await refresh();
        if (cancelled || stop.current) return;
        schedule();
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
  }, [enabled, taskId, refresh]);

  return { task, state, runtime, validation, error, loading, refresh };
}
