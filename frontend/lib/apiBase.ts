/**
 * 后端 API 基址。
 *
 * 优先 `NEXT_PUBLIC_API_BASE`（生产/容器构建时注入）；
 * 未配置时默认走「与页面同主机的 7001 端口」——这样无论用 localhost、
 * 内网 IP 还是公网 IP 打开前端，都不会把 API 指向访客自己的机器。
 */

export function resolveApiBase(): string {
  const configured = process.env.NEXT_PUBLIC_API_BASE?.trim();
  if (configured) return configured.replace(/\/+$/, '');
  if (typeof window !== 'undefined' && window.location.hostname) {
    return `${window.location.protocol}//${window.location.hostname}:7001`;
  }
  // SSR / 构建期：后端 dev 实例固定 7001（见 service/.env.dev）
  return 'http://localhost:7001';
}

export const API_BASE = resolveApiBase();
