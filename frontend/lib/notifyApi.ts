/** 邮件通知配置页 API 客户端（走 authFetch，Bearer token）。 */

import { authFetch } from './authClient';

export interface NotifySchedule {
  id: string;
  /** HH:MM（Asia/Shanghai）。 */
  time: string;
  recipients: string[];
  enabled: boolean;
  label: string;
}

export interface NotifySettings {
  sender_email: string;
  smtp_host: string;
  smtp_port: number;
  schedules: NotifySchedule[];
  /** 是否已配置授权码；GET 永不返回授权码本身。 */
  has_password: boolean;
}

export interface NotifyScheduleUpdate {
  /** 新增计划可省略，服务端自动分配。 */
  id?: string;
  time: string;
  recipients: string[];
  enabled: boolean;
  label: string;
}

export interface NotifySettingsUpdate {
  sender_email: string;
  smtp_host: string;
  smtp_port: number;
  schedules: NotifyScheduleUpdate[];
  /** 为空 = 保留旧授权码。 */
  password?: string;
}

export interface TestSendResult {
  sent: boolean;
  date: string;
  recipients: string[];
  /** 发送失败时的具体原因（sent=false 时非空）。 */
  error?: string;
}

export interface TestSendRequest {
  date?: string | null;
  schedule_id?: string | null;
  recipients?: string[] | null;
}

async function request<T>(path: string, init: RequestInit = {}): Promise<T> {
  const resp = await authFetch(path, init);
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const body = (await resp.json()) as { detail?: unknown };
      detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
    } catch {
      /* 非 JSON 错误体 */
    }
    throw new Error(detail);
  }
  return (await resp.json()) as T;
}

export const notifyApi = {
  getSettings: () => request<NotifySettings>('/admin/notify/settings'),

  updateSettings: (payload: NotifySettingsUpdate) =>
    request<NotifySettings>('/admin/notify/settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),

  testSend: (payload: TestSendRequest = {}) =>
    request<TestSendResult>('/admin/notify/test-send', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
};
