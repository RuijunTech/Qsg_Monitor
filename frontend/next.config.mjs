/** @type {import('next').NextConfig} */
const nextConfig = {
  // M4 骨架不配 ESLint；后续里程碑再接入
  eslint: { ignoreDuringBuilds: true },
  
  // API 代理配置（将 /api 路径代理到后端）
  async rewrites() {
    const apiBase = process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:8001';
    return [
      {
        source: '/api/:path*',
        destination: `${apiBase}/:path*`,
      },
    ];
  },
};

export default nextConfig;
