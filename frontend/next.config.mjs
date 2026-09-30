/** @type {import('next').NextConfig} */
const nextConfig = {
  // 生成 .next/standalone/server.js，供容器镜像独立运行（不影响 systemd 的 next start）
  output: 'standalone',

  // M4 骨架不配 ESLint；后续里程碑再接入
  eslint: { ignoreDuringBuilds: true },
  
  // API 代理配置（将 /api 路径代理到后端）
  async rewrites() {
    const apiBase = process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:7001';
    return [
      {
        source: '/api/:path*',
        destination: `${apiBase}/:path*`,
      },
    ];
  },
};

export default nextConfig;
