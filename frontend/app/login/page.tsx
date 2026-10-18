'use client';

import { useState } from 'react';
import { useRouter } from 'next/navigation';
import { login, LoginError, API_BASE, resolveNext } from '@/lib/authClient';

export default function LoginPage() {
  const [username, setUsername] = useState('demo');
  const [password, setPassword] = useState('demo');
  const [error, setError] = useState('');
  const router = useRouter();

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    setError('');
    try {
      // 登录成功即由 authClient 写入 token 对（access + refresh）
      await login(username, password);
      // 从 401 兜底跳转带过来的回跳地址；不合法则回落看板。
      const next =
        typeof window === 'undefined'
          ? '/board'
          : resolveNext(new URLSearchParams(window.location.search).get('next'));
      router.replace(next);
    } catch (cause: unknown) {
      // 区分凭据错误与网络/CORS 失败（后者含跨域被拦截、后端不可达）
      if (cause instanceof LoginError && cause.kind === 'network') {
        setError(`无法连接后端（${API_BASE}）：请检查后端是否可达、是否被跨域策略拦截`);
      } else {
        setError('登录失败：用户名或密码错误');
      }
    }
  }

  return (
    <form onSubmit={onSubmit} style={{ maxWidth: 320, margin: '80px auto', display: 'flex', flexDirection: 'column', gap: 12 }}>
      <h1>Qsg_Monitor 登录</h1>
      <input value={username} onChange={(e) => setUsername(e.target.value)} placeholder="用户名" />
      <input type="password" value={password} onChange={(e) => setPassword(e.target.value)} placeholder="密码" />
      <button type="submit">登录</button>
      {error && <p style={{ color: 'red' }}>{error}</p>}
    </form>
  );
}
