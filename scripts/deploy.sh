#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────
# deploy.sh · 在 Linux 服务器上用 Podman 部署 Qsg_Monitor 前端镜像
#
# 用法：
#   ./deploy.sh                 # 不传参 = 部署 latest（最新正式版）
#   ./deploy.sh v1.0.0          # 部署指定 tag
#   ./deploy.sh dev-abc1234     # 部署某个 dev 构建
#   PORT=3001 ./deploy.sh v1.0.0
#
# 回滚：用不可变 tag 重新执行本脚本即可（prune 只清悬空镜像，带 tag 的旧版保留）：
#   ./deploy.sh v0.9.3
#     latest 是移动 tag，会被新发版覆盖；脚本每次会打印它实际解析到的 digest，
#     需要精确回滚时可用 `podman run ...<IMAGE>@sha256:<digest>`。
#
# 可覆盖的环境变量：
#   REGISTRY   ACR 主机（默认已填好）
#   NAMESPACE  ACR 命名空间（默认已填好）
#   NAME       容器名（默认 qsg-frontend）
#   PORT       宿主端口（默认 3001）
# ─────────────────────────────────────────────────────────────────
set -euo pipefail

REGISTRY="${REGISTRY:-hlib-test-260528-registry.cn-wulanchabu.cr.aliyuncs.com}"
NAMESPACE="${NAMESPACE:-quant-next}"
IMAGE="qsg-monitor-frontend"
NAME="${NAME:-qsg-frontend}"
PORT="${PORT:-3001}"

# 不传 tag 时默认 latest（最新正式版）
TAG="${1:-latest}"
FULL="${REGISTRY}/${NAMESPACE}/${IMAGE}:${TAG}"

echo "▶ [1/4] 拉取镜像 $FULL"
# 先拉取：下载期间旧容器仍在服务，失败也不会停掉现有服务
podman pull "$FULL"

# 移动 tag（如 latest）会被新发版覆盖，这里把本次实际生效的 digest 打出来/记下来，便于精确回滚
DIGEST="$(podman inspect "$FULL" --format '{{.Digest}}')"
echo "          本次版本：${TAG} -> ${DIGEST}"
echo "$(date -Iseconds) ${FULL} ${DIGEST}" >> "${HOME}/.qsg-deploy-history.log"

echo "▶ [2/4] 停止并删除旧容器 $NAME"
podman rm -f "$NAME" 2>/dev/null || true

echo "▶ [3/4] 启动新容器（宿主 ${PORT} -> 容器 3000）"
podman run -d --name "$NAME" \
  -p "${PORT}:3000" \
  -e PORT=3000 \
  -e HOSTNAME=0.0.0.0 \
  --restart=always \
  "$FULL"

echo "▶ [4/4] 清理悬空镜像（不加 -a，保留可回滚的带 tag 镜像）"
podman image prune -f

echo ""
echo "✓ 已部署 ${TAG}，监听 http://0.0.0.0:${PORT}"
podman ps --filter "name=${NAME}"
echo ""
echo "查看日志: podman logs -f ${NAME}"
