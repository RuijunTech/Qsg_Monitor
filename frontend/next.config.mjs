/** @type {import('next').NextConfig} */
const nextConfig = {
  // M4 骨架不配 ESLint；后续里程碑再接入
  eslint: { ignoreDuringBuilds: true },
};

export default nextConfig;
