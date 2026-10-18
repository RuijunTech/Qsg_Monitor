/** 版本切换控制面 API 客户端。所有请求走 authFetch（Bearer token）。 */

import { authFetch } from './authClient';
import type {
  AliasInfo,
  CreateTaskResponse,
  ReleaseInfo,
  RuntimeOverview,
  RuntimeState,
  TaskDetail,
  TaskLogPage,
  ValidationMetric,
} from './scoringTypes';

export const MAX_UPLOAD_BYTES = 200 * 1024 * 1024;

export class ScoringApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const resp = await authFetch(path, init);
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const body = await resp.json();
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* 非 JSON 错误体 */
    }
    throw new ScoringApiError(resp.status, detail);
  }
  if (resp.status === 204) return undefined as T;
  return (await resp.json()) as T;
}

export const scoringApi = {
  getState: () => request<RuntimeState>('/admin/scoring/state'),
  getRuntime: () => request<RuntimeOverview>('/admin/scoring/runtime'),
  listReleases: (limit = 50) =>
    request<ReleaseInfo[]>(`/admin/scoring/releases?limit=${limit}`),
  getTask: (taskId: string) => request<TaskDetail>(`/admin/scoring/tasks/${taskId}`),
  getTaskLogs: (taskId: string, options: { limit?: number; offset?: number; level?: string } = {}) => {
    const params = new URLSearchParams();
    params.set('limit', String(options.limit ?? 50));
    params.set('offset', String(options.offset ?? 0));
    if (options.level) params.set('level', options.level);
    return request<TaskLogPage>(
      `/admin/scoring/tasks/${taskId}/logs?${params.toString()}`,
    );
  },
  getValidation: (taskId: string) =>
    request<ValidationMetric[]>(`/admin/scoring/tasks/${taskId}/validation`),
  listAliases: () => request<AliasInfo[]>('/admin/scoring/aliases'),
  createUpgradeTask: (factorSessionId?: string, scoreSessionId?: string) =>
    request<CreateTaskResponse>('/admin/scoring/tasks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        operation: 'upgrade',
        factor_upload_session_id: factorSessionId ?? null,
        score_upload_session_id: scoreSessionId ?? null,
      }),
    }),
  finishObservation: (taskId: string) =>
    request<{ task_id: string; status: string }>(
      `/admin/scoring/tasks/${taskId}/finish-observation`,
      { method: 'POST' },
    ),
  confirm: (taskId: string) =>
    request<{ task_id: string; status: string; activation_seq: number }>(
      `/admin/scoring/tasks/${taskId}/confirm`,
      { method: 'POST' },
    ),
  cancel: (taskId: string) =>
    request<{ task_id: string; status: string }>(
      `/admin/scoring/tasks/${taskId}/cancel`,
      { method: 'POST' },
    ),
  retry: (taskId: string) =>
    request<{ task_id: string; status: string; resume_step?: string | null }>(
      `/admin/scoring/tasks/${taskId}/retry`,
      { method: 'POST' },
    ),
  rollback: (targetReleaseId: string, skipObservation = false) =>
    request<CreateTaskResponse>('/admin/scoring/commands/rollback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        target_release_id: targetReleaseId,
        skip_observation: skipObservation,
      }),
    }),
  /** 流式上传（XHR 才能拿到进度）；返回 upload_session_id。 */
  upload: (
    file: File,
    kind: 'factor' | 'score',
    onProgress?: (ratio: number) => void,
    sessionId?: string,
  ) =>
    new Promise<{
      upload_session_id: string;
      files?: Array<{ filename: string; sha256: string; size: number }>;
    }>((resolve, reject) => {
      if (file.size > MAX_UPLOAD_BYTES) {
        reject(new ScoringApiError(413, '单文件不得超过 200MB'));
        return;
      }
      const form = new FormData();
      // 后端按字段名区分构件类型（factor / score），不是 kind + file。
      form.append(kind, file, file.name);
      if (sessionId) form.append('upload_session_id', sessionId);
      const xhr = new XMLHttpRequest();
      xhr.open('POST', `${process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:8000'}/admin/scoring/uploads`);
      const token = typeof window !== 'undefined' ? sessionStorage.getItem('access_token') : null;
      if (token) xhr.setRequestHeader('Authorization', `Bearer ${token}`);
      xhr.upload.onprogress = (event) => {
        if (event.lengthComputable && onProgress) onProgress(event.loaded / event.total);
      };
      xhr.onerror = () => reject(new ScoringApiError(0, '网络错误'));
      xhr.onload = () => {
        if (xhr.status >= 200 && xhr.status < 300) {
          try {
            resolve(JSON.parse(xhr.responseText));
          } catch {
            reject(new ScoringApiError(xhr.status, '响应解析失败'));
          }
        } else {
          let detail = `HTTP ${xhr.status}`;
          try {
            const body = JSON.parse(xhr.responseText);
            if (typeof body.detail === 'string') detail = body.detail;
          } catch {
            /* ignore */
          }
          reject(new ScoringApiError(xhr.status, detail));
        }
      };
      xhr.send(form);
    }),
};
