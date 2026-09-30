export const API_BASE = process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:8000';

/** 登录失败的具体类型（供登录页区分提示）。 */
export class LoginError extends Error {
  constructor(public kind: 'credentials' | 'network') {
    super(kind === 'credentials' ? 'invalid credentials' : 'network error');
  }
}

export async function login(username: string, password: string): Promise<string> {
  let resp: Response;
  try {
    resp = await fetch(`${API_BASE}/auth/login`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    });
  } catch {
    // fetch 本身抛异常 = 网络/CORS 层面失败（后端未收到或被浏览器拦截）
    throw new LoginError('network');
  }
  if (resp.status === 401) throw new LoginError('credentials');
  if (!resp.ok) throw new LoginError('network');
  const data = await resp.json();
  return data.access_token;
}

export function getToken(): string | null {
  if (typeof window === 'undefined') return null;
  // TODO(M5+)：改用 httpOnly cookie，sessionStorage 仅骨架够用
  return sessionStorage.getItem('access_token');
}

export async function authFetch(path: string, options: RequestInit = {}): Promise<Response> {
  const token = getToken();
  const headers: Record<string, string> = {
    ...(options.headers as Record<string, string> | undefined),
  };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  return fetch(`${API_BASE}${path}`, { ...options, headers });
}
