/** 鉴权客户端：token 存取、静默续期、401 兜底跳登录（带 next）。 */

export const API_BASE = process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:8000';

const ACCESS_KEY = 'access_token';
const REFRESH_KEY = 'refresh_token';
/** access token 剩余寿命不足该值时提前续期（秒）。 */
const RENEW_SKEW_S = 60;
/** 两次 refresh 的最小间隔：防客户端时钟偏差导致的刷新风暴。 */
const REFRESH_MIN_INTERVAL_MS = 10_000;
/** 续期失败后的兜底页面。 */
const FALLBACK_NEXT = '/board';

/** 登录失败的具体类型（供登录页区分提示）。 */
export class LoginError extends Error {
  constructor(public kind: 'credentials' | 'network') {
    super(kind === 'credentials' ? 'invalid credentials' : 'network error');
  }
}

export interface TokenPair {
  access_token: string;
  refresh_token: string;
}

function readStored(key: string): string | null {
  if (typeof window === 'undefined') return null;
  const value = sessionStorage.getItem(key);
  // 防御历史脏值（例如登录响应异常时写入的字符串 "undefined"）。
  if (!value || value === 'undefined' || value === 'null') return null;
  return value;
}

export function getToken(): string | null {
  return readStored(ACCESS_KEY);
}

function getRefreshToken(): string | null {
  return readStored(REFRESH_KEY);
}

export function saveTokens(pair: Partial<TokenPair>): void {
  if (typeof window === 'undefined') return;
  if (pair.access_token) sessionStorage.setItem(ACCESS_KEY, pair.access_token);
  if (pair.refresh_token) sessionStorage.setItem(REFRESH_KEY, pair.refresh_token);
}

export function clearTokens(): void {
  if (typeof window === 'undefined') return;
  sessionStorage.removeItem(ACCESS_KEY);
  sessionStorage.removeItem(REFRESH_KEY);
}

function expiryOf(token: string | null): number | null {
  if (!token) return null;
  const part = token.split('.')[1];
  if (!part) return null;
  try {
    const b64 = part.replace(/-/g, '+').replace(/_/g, '/');
    const payload = JSON.parse(atob(b64 + '='.repeat(-b64.length % 4))) as { exp?: number };
    return typeof payload.exp === 'number' ? payload.exp : null;
  } catch {
    return null;
  }
}

function isExpired(token: string | null): boolean {
  const exp = expiryOf(token);
  return exp !== null && exp * 1000 <= Date.now();
}

function isExpiringSoon(token: string | null): boolean {
  const exp = expiryOf(token);
  return exp !== null && exp * 1000 - Date.now() <= RENEW_SKEW_S * 1000;
}

export async function login(username: string, password: string): Promise<TokenPair> {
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
  // 兼容旧后端（只返回 access_token，无 /auth/refresh）：仍允许登录，只是无法静默续期。
  if (!data?.access_token) throw new LoginError('network');
  const pair: TokenPair = {
    access_token: data.access_token,
    refresh_token: data.refresh_token ?? '',
  };
  saveTokens(pair);
  return pair;
}

// ── 静默续期 ──────────────────────────────────────────────────────
let refreshing: Promise<boolean> | null = null;
let lastRefreshAt = 0;

/** 单飞续期：并发请求共享同一次 refresh，失败不抛异常（返回 false）。 */
function refreshTokens(): Promise<boolean> {
  if (refreshing) return refreshing;
  const refreshToken = getRefreshToken();
  if (!refreshToken) return Promise.resolve(false);
  if (Date.now() - lastRefreshAt < REFRESH_MIN_INTERVAL_MS) return Promise.resolve(false);

  refreshing = (async () => {
    try {
      const resp = await fetch(`${API_BASE}/auth/refresh`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ refresh_token: refreshToken }),
      });
      if (!resp.ok) return false;
      const data = (await resp.json()) as Partial<TokenPair>;
      if (!data.access_token) return false;
      saveTokens(data);
      lastRefreshAt = Date.now();
      return true;
    } catch {
      return false;
    } finally {
      refreshing = null;
    }
  })();
  return refreshing;
}

/**
 * 保证手上有一个可用的 access token：
 * 快过期（或已过期）就先续期；续期不可用但 token 还没硬过期时放行，由服务端裁决。
 * 返回 false 表示需要重新登录。
 */
export async function ensureFreshToken(): Promise<boolean> {
  const token = getToken();
  if (!token) return false;
  if (!isExpiringSoon(token)) return true;
  if (await refreshTokens()) return true;
  // 刚续期过（可能是客户端时钟偏快）：信任服务端，避免刷新/跳转风暴。
  if (Date.now() - lastRefreshAt < REFRESH_MIN_INTERVAL_MS) return true;
  return !isExpired(token);
}

// ── 401 兜底：带 next 跳登录（单飞，防多次 replace / 循环） ─────────
let redirecting = false;

export function redirectToLogin(): void {
  if (typeof window === 'undefined' || redirecting) return;
  redirecting = true;
  clearTokens();
  const here = window.location.pathname + window.location.search;
  const isLoginPage = here.startsWith('/login');
  window.location.replace(
    isLoginPage ? '/login' : `/login?next=${encodeURIComponent(here)}`,
  );
}

/** 校验登录后的回跳地址：只接受站内相对路径，避免 open redirect / 登录页自环。 */
export function resolveNext(raw: string | null): string {
  if (!raw) return FALLBACK_NEXT;
  if (!raw.startsWith('/') || raw.startsWith('//') || raw.startsWith('/login')) {
    return FALLBACK_NEXT;
  }
  return raw;
}

function rawFetch(path: string, options: RequestInit): Promise<Response> {
  const token = getToken();
  const headers: Record<string, string> = {
    ...(options.headers as Record<string, string> | undefined),
  };
  if (token) headers['Authorization'] = `Bearer ${token}`;
  return fetch(`${API_BASE}${path}`, { ...options, headers });
}

export async function authFetch(path: string, options: RequestInit = {}): Promise<Response> {
  await ensureFreshToken();
  const usedToken = getToken();
  let resp = await rawFetch(path, options);
  if (resp.status !== 401) return resp;
  // 并发请求可能已经完成续期：token 变了就直接重试，别把用户踢去登录。
  if (getToken() !== usedToken) {
    resp = await rawFetch(path, options);
    if (resp.status !== 401) return resp;
  }
  // 401：续期一次再重试；仍失败则跳登录（保留当前页面作为 next）。
  if (await refreshTokens()) {
    resp = await rawFetch(path, options);
    if (resp.status !== 401) return resp;
  }
  redirectToLogin();
  return resp;
}

/** 上传等非 authFetch 通道（XHR）在 401 后手动续期用。 */
export function refreshAccessToken(): Promise<boolean> {
  return refreshTokens();
}
