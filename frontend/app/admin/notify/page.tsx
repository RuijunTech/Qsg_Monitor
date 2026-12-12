'use client';

import Link from 'next/link';
import { useCallback, useEffect, useState } from 'react';

import { ensureFreshToken, redirectToLogin } from '@/lib/authClient';
import { notifyApi, type NotifySchedule } from '@/lib/notifyApi';

/** 表单里的一条发送计划（recipients 用换行文本，便于编辑）。 */
interface ScheduleForm {
  /** 本地 React key，新增行稳定。 */
  clientId: string;
  /** 服务端 id；新增行为 undefined。 */
  id?: string;
  time: string;
  recipients: string;
  enabled: boolean;
  label: string;
}

const newClientId = () => `sched-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`;

const newSchedule = (): ScheduleForm => ({
  clientId: newClientId(),
  id: undefined,
  time: '15:00',
  recipients: '',
  enabled: true,
  label: '',
});

const toScheduleForm = (schedule: NotifySchedule): ScheduleForm => ({
  clientId: schedule.id,
  id: schedule.id,
  time: schedule.time,
  recipients: schedule.recipients.join('\n'),
  enabled: schedule.enabled,
  label: schedule.label,
});

const splitRecipients = (text: string): string[] =>
  text
    .split(/[\n,;]/)
    .map((item) => item.trim())
    .filter(Boolean);

/** 常见邮箱域名 → 推荐 SMTP（与后端 mailer.smtp_hint 同口径）。 */
const SMTP_SUGGESTIONS: Array<{ pattern: RegExp; host: string; port: number }> = [
  { pattern: /@(vip\.)?qq\.com$|@foxmail\.com$/i, host: 'smtp.qq.com', port: 465 },
  { pattern: /@(163|126|yeah)\.(com|net)$/i, host: 'smtp.163.com', port: 465 },
  { pattern: /@gmail\.com$/i, host: 'smtp.gmail.com', port: 587 },
  { pattern: /@sina\.(com|cn)$/i, host: 'smtp.sina.com', port: 465 },
  { pattern: /@aliyun\.com$/i, host: 'smtp.aliyun.com', port: 465 },
];

function suggestSmtp(email: string): { host: string; port: number } | null {
  const hit = SMTP_SUGGESTIONS.find((item) => item.pattern.test(email.trim()));
  return hit ? { host: hit.host, port: hit.port } : null;
}

/** 每日看板邮件配置：发件邮箱 / SMTP / 授权码 + 每日多个发送时间点及各自收件人。 */
export default function NotifyAdminPage() {
  const [ready, setReady] = useState(false);
  const [saving, setSaving] = useState(false);
  const [sendingKey, setSendingKey] = useState<string | null>(null);
  const [senderEmail, setSenderEmail] = useState('');
  const [smtpHost, setSmtpHost] = useState('smtp.qq.com');
  const [smtpPort, setSmtpPort] = useState(465);
  const [password, setPassword] = useState('');
  const [hasPassword, setHasPassword] = useState(false);
  const [schedules, setSchedules] = useState<ScheduleForm[]>([]);
  const [message, setMessage] = useState<{ kind: 'ok' | 'error'; text: string } | null>(null);

  useEffect(() => {
    let alive = true;
    void (async () => {
      const ok = await ensureFreshToken();
      if (!alive) return;
      if (!ok) {
        redirectToLogin();
        return;
      }
      try {
        const cfg = await notifyApi.getSettings();
        if (!alive) return;
        setSenderEmail(cfg.sender_email);
        // 已保存配置里若发件邮箱域名与默认 SMTP 服务器不匹配（如 163 邮箱配了
        // smtp.qq.com），自动纠正表单，用户只需点一次保存。
        const suggestion = suggestSmtp(cfg.sender_email);
        const hostIsDefault = !cfg.smtp_host || cfg.smtp_host === 'smtp.qq.com';
        setSmtpHost(
          suggestion && hostIsDefault && suggestion.host !== cfg.smtp_host
            ? suggestion.host
            : cfg.smtp_host,
        );
        setSmtpPort(
          suggestion && hostIsDefault && suggestion.host !== cfg.smtp_host
            ? suggestion.port
            : cfg.smtp_port,
        );
        setHasPassword(cfg.has_password);
        setSchedules(cfg.schedules.map(toScheduleForm));
      } catch (err) {
        setMessage({ kind: 'error', text: err instanceof Error ? err.message : String(err) });
      } finally {
        if (alive) setReady(true);
      }
    })();
    return () => {
      alive = false;
    };
  }, []);

  const patchSchedule = useCallback((clientId: string, patch: Partial<ScheduleForm>) => {
    setSchedules((prev) =>
      prev.map((item) => (item.clientId === clientId ? { ...item, ...patch } : item)),
    );
  }, []);

  const addSchedule = useCallback(() => {
    setSchedules((prev) => [...prev, newSchedule()]);
  }, []);

  const removeSchedule = useCallback((clientId: string) => {
    setSchedules((prev) => prev.filter((item) => item.clientId !== clientId));
  }, []);

  const onSenderEmailChange = useCallback((value: string) => {
    setSenderEmail(value);
    const suggestion = suggestSmtp(value);
    if (suggestion) {
      setSmtpHost((prevHost) => {
        const hostIsDefault = prevHost === '' || prevHost === 'smtp.qq.com';
        if (hostIsDefault && suggestion.host !== prevHost) {
          setSmtpPort(suggestion.port);
          return suggestion.host;
        }
        return prevHost;
      });
    }
  }, []);

  const save = useCallback(async () => {
    setSaving(true);
    setMessage(null);
    try {
      const cfg = await notifyApi.updateSettings({
        sender_email: senderEmail,
        smtp_host: smtpHost,
        smtp_port: Number(smtpPort),
        schedules: schedules.map((item) => ({
          id: item.id,
          time: item.time,
          recipients: splitRecipients(item.recipients),
          enabled: item.enabled,
          label: item.label,
        })),
        password: password || undefined, // 空 = 保留旧授权码
      });
      setHasPassword(cfg.has_password);
      setPassword('');
      // 用服务端返回的 id 回填（新增行拿到真实 id）。
      setSchedules((prev) =>
        prev.map((item, index) => ({ ...item, id: cfg.schedules[index]?.id ?? item.id })),
      );
      setMessage({ kind: 'ok', text: '已保存' });
    } catch (err) {
      setMessage({ kind: 'error', text: err instanceof Error ? err.message : String(err) });
    } finally {
      setSaving(false);
    }
  }, [senderEmail, smtpHost, smtpPort, schedules, password]);

  const testSendRow = useCallback(async (schedule: ScheduleForm) => {
    const key = schedule.clientId;
    setSendingKey(key);
    setMessage(null);
    try {
      const result = await notifyApi.testSend({
        recipients: splitRecipients(schedule.recipients),
      });
      if (result.sent) {
        setMessage({
          kind: 'ok',
          text: `已发送当日看板（${result.date}）→ ${result.recipients.join(', ')}`,
        });
      } else {
        setMessage({ kind: 'error', text: result.error || '发送失败' });
      }
    } catch (err) {
      setMessage({ kind: 'error', text: err instanceof Error ? err.message : String(err) });
    } finally {
      setSendingKey(null);
    }
  }, []);

  const inputStyle = {
    width: '100%',
    padding: 6,
    fontSize: 14,
    boxSizing: 'border-box' as const,
    border: '1px solid #cbd5e1',
    borderRadius: 4,
  };
  const labelStyle = { fontSize: 13, color: '#334155' } as const;
  const hintStyle = { fontSize: 12, color: '#64748b' } as const;

  return (
    <main style={{ maxWidth: 860, margin: '0 auto', padding: 24 }}>
      <p style={{ fontSize: 13 }}>
        <Link href="/admin" style={{ color: '#0369a1' }}>
          ← 管理控制台
        </Link>
      </p>
      <h1>每日看板邮件</h1>
      <p style={{ color: '#666', fontSize: 14 }}>
        后端进程常驻调度：每个**交易日**按下方各时间点自动把「首次触板/炸板日志」表格发给
        对应收件人（周末/节假日不发，与是否有人访问页面无关）。授权码仅加密保存在服务器，
        本页不回显明文。
      </p>

      {message && (
        <p
          style={{
            background: message.kind === 'ok' ? '#f0fdf4' : '#fef2f2',
            color: message.kind === 'ok' ? '#15803d' : '#b91c1c',
            padding: 8,
            borderRadius: 4,
            fontSize: 13,
            whiteSpace: 'pre-wrap',
          }}
        >
          {message.text}
        </p>
      )}

      {!ready ? (
        <p style={{ fontSize: 13, color: '#94a3b8' }}>加载中…</p>
      ) : (
        <div style={{ display: 'grid', gap: 16 }}>
          <div>
            <label style={labelStyle}>发件邮箱</label>
            <input
              value={senderEmail}
              onChange={(e) => onSenderEmailChange(e.target.value)}
              placeholder="name@example.com"
              style={inputStyle}
            />
            {suggestSmtp(senderEmail) && suggestSmtp(senderEmail)!.host !== smtpHost && (
              <p style={hintStyle}>
                提示：该邮箱通常使用 {suggestSmtp(senderEmail)!.host}:
                {suggestSmtp(senderEmail)!.port}，请确认下方 SMTP 服务器配置。
              </p>
            )}
          </div>

          <div style={{ display: 'grid', gridTemplateColumns: '1fr 120px', gap: 12 }}>
            <div>
              <label style={labelStyle}>SMTP 服务器</label>
              <input
                value={smtpHost}
                onChange={(e) => setSmtpHost(e.target.value)}
                placeholder="smtp.163.com"
                style={inputStyle}
              />
            </div>
            <div>
              <label style={labelStyle}>端口</label>
              <input
                type="number"
                value={smtpPort}
                onChange={(e) => setSmtpPort(Number(e.target.value))}
                style={inputStyle}
              />
            </div>
          </div>

          <div>
            <label style={labelStyle}>授权码（SMTP 密码）</label>
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={hasPassword ? '已配置，留空则保持不变' : '例如 163 邮箱的客户端授权码'}
              autoComplete="new-password"
              style={inputStyle}
            />
            <p style={hintStyle}>输入新授权码才会更新；留空保存时保留原值。</p>
          </div>

          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 12, marginBottom: 8 }}>
              <label style={{ ...labelStyle, fontWeight: 600, fontSize: 14 }}>
                每日发送时间点
              </label>
              <button
                onClick={addSchedule}
                style={{
                  padding: '4px 10px',
                  background: '#f1f5f9',
                  color: '#0f172a',
                  border: '1px solid #cbd5e1',
                  borderRadius: 6,
                  cursor: 'pointer',
                }}
              >
                + 添加发送时间
              </button>
            </div>

            {schedules.length === 0 ? (
              <p style={{ ...hintStyle, padding: 8, background: '#f8fafc', borderRadius: 6 }}>
                还没有发送计划。点「添加发送时间」配置，例如 14:30 先发自己、15:00 再发客户。
              </p>
            ) : (
              <div style={{ display: 'grid', gap: 8 }}>
                {schedules.map((schedule) => (
                  <div
                    key={schedule.clientId}
                    style={{
                      display: 'grid',
                      gridTemplateColumns: '110px 1fr 140px auto',
                      gap: 8,
                      alignItems: 'start',
                      padding: 10,
                      border: '1px solid #e2e8f0',
                      borderRadius: 8,
                      background: '#f8fafc',
                    }}
                  >
                    <div>
                      <label style={labelStyle}>时间</label>
                      <input
                        type="time"
                        value={schedule.time}
                        onChange={(e) => patchSchedule(schedule.clientId, { time: e.target.value })}
                        style={{ ...inputStyle, fontFamily: 'monospace' }}
                      />
                    </div>
                    <div>
                      <label style={labelStyle}>收件人（每行一个）</label>
                      <textarea
                        value={schedule.recipients}
                        onChange={(e) =>
                          patchSchedule(schedule.clientId, { recipients: e.target.value })
                        }
                        rows={3}
                        placeholder={'me@example.com\ncustomer@example.com'}
                        style={{ ...inputStyle, fontFamily: 'monospace', resize: 'vertical' }}
                      />
                    </div>
                    <div style={{ display: 'grid', gap: 6 }}>
                      <div>
                        <label style={labelStyle}>备注</label>
                        <input
                          value={schedule.label}
                          onChange={(e) => patchSchedule(schedule.clientId, { label: e.target.value })}
                          placeholder="例如：提前自查 / 正式发送"
                          style={inputStyle}
                        />
                      </div>
                      <label
                        style={{ ...labelStyle, display: 'flex', alignItems: 'center', gap: 6 }}
                      >
                        <input
                          type="checkbox"
                          checked={schedule.enabled}
                          onChange={(e) =>
                            patchSchedule(schedule.clientId, { enabled: e.target.checked })
                          }
                        />
                        启用
                      </label>
                    </div>
                    <div style={{ display: 'grid', gap: 6 }}>
                      <button
                        onClick={() => void testSendRow(schedule)}
                        disabled={sendingKey !== null}
                        style={{
                          padding: '6px 10px',
                          background: '#0369a1',
                          color: '#fff',
                          border: 'none',
                          borderRadius: 6,
                          cursor: sendingKey !== null ? 'default' : 'pointer',
                        }}
                      >
                        {sendingKey === schedule.clientId ? '发送中…' : '测试发送'}
                      </button>
                      <button
                        onClick={() => removeSchedule(schedule.clientId)}
                        style={{
                          padding: '6px 10px',
                          background: '#fff',
                          color: '#b91c1c',
                          border: '1px solid #fecaca',
                          borderRadius: 6,
                          cursor: 'pointer',
                        }}
                      >
                        删除
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div>
            <button
              onClick={() => void save()}
              disabled={saving}
              style={{
                padding: '8px 20px',
                background: '#0f172a',
                color: '#fff',
                border: 'none',
                borderRadius: 6,
                cursor: saving ? 'default' : 'pointer',
              }}
            >
              {saving ? '保存中…' : '保存配置'}
            </button>
          </div>
        </div>
      )}
    </main>
  );
}
