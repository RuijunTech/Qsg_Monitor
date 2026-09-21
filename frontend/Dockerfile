# syntax=docker/dockerfile:1
# Qsg_Monitor 前端镜像（Next.js standalone 多阶段构建）
# 构建上下文必须是 frontend/ 目录：
#   podman build --build-arg NEXT_PUBLIC_API_BASE=http://39.101.1.234:8001 -t qsg-monitor-frontend:local .

# ---------- deps：安装完整依赖（含 devDependencies，构建期需要） ----------
FROM node:20-alpine AS deps
WORKDIR /app
RUN apk add --no-cache libc6-compat
COPY package.json package-lock.json ./
RUN npm ci

# ---------- builder：执行 next build ----------
FROM node:20-alpine AS builder
WORKDIR /app
# NEXT_PUBLIC_* 会被内联进客户端 bundle，只能在构建期注入；
# 运行时 `podman run -e NEXT_PUBLIC_API_BASE=...` 无效（见 docs/api_base_config_fix.md）。
ARG NEXT_PUBLIC_API_BASE
ENV NEXT_PUBLIC_API_BASE=$NEXT_PUBLIC_API_BASE
ENV NEXT_TELEMETRY_DISABLED=1
COPY --from=deps /app/node_modules ./node_modules
COPY . .
# 仓库暂无 frontend/public/，兜底建空目录，避免 runner 阶段 COPY 失败
RUN mkdir -p public
RUN npm run build

# ---------- runner：仅保留 standalone 产物，非 root 运行 ----------
FROM node:20-alpine AS runner
WORKDIR /app
ENV NODE_ENV=production \
    PORT=3000 \
    HOSTNAME=0.0.0.0 \
    NEXT_TELEMETRY_DISABLED=1
RUN addgroup -g 1001 -S nodejs && adduser -S -u 1001 -G nodejs nextjs
COPY --from=builder /app/public ./public
COPY --from=builder --chown=nextjs:nodejs /app/.next/standalone ./
COPY --from=builder --chown=nextjs:nodejs /app/.next/static ./.next/static
USER nextjs
EXPOSE 3000
CMD ["node", "server.js"]
