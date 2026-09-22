# 前端容器化：构建、推送与部署

本文说明 `frontend/`（Next.js）的**镜像构建逻辑、推送逻辑、部署逻辑与使用方式**。范围仅限前端；后端（`service/`，Python/FastAPI）目前不走镜像，见文末「范围之外」。

## 相关文件

| 文件 | 作用 |
|---|---|
| `frontend/Dockerfile` | 镜像定义（Next.js standalone 多阶段构建） |
| `.github/workflows/docker-publish.yml` | CI：构建镜像并推送到阿里云 ACR |
| `scripts/deploy.sh` | 部署：在目标机上 `podman pull` + 重建容器 |
| `next.config.mjs` | `output: 'standalone'`、`/api/*` 反向代理（rewrites） |
| `frontend/.dockerignore` | 构建上下文排除项 |

---

## 1. 总览

```
开发者 commit
    │
    ├─ push 分支 dev ───────┐
    └─ push tag v1.0.0 ─────┤
                            ▼
              GitHub Actions（ubuntu-latest 托管 runner，可访问公网）
                            │
                            ├─ Checkout
                            ├─ Compute image tags
                            ├─ buildah-build    （构建镜像，无需 Docker 守护进程）
                            └─ push-to-registry （登录并把镜像推入 ACR）
                            │
                            ▼
              阿里云 ACR（企业版，镜像仓库）
              hlib-test-260528-registry.cn-wulanchabu.cr.aliyuncs.com
              └─ quant-next/qsg-monitor-frontend:<tag>
                            │
                            ▼
              ECS：scripts/deploy.sh
              podman pull → 替换容器 → podman run -d（后台常驻）
```

**核心设计**：构建集中在 CI（GitHub 托管 runner 有公网、有干净环境），ECS **只拉取不构建**。这样 ECS 无需访问 `docker.io`/`registry.npmjs.org`，也不需要在生产机上装 Node 工具链。

---

## 2. 构建逻辑

### 2.1 触发条件

`on`：

| 事件 | 是否触发 |
|---|---|
| push 分支 `dev` | ✅ |
| push tag `v*.*.*`（如 `v1.0.0`） | ✅ |
| 手动 `workflow_dispatch` | ✅ |
| push 其它分支（如 `main`） | ❌ 不触发 |

并发控制：同一 `github.ref` 的构建只保留最新一次（`concurrency.cancel-in-progress: true`），避免连续提交堆积。

### 2.2 tag 计算规则

`.github/workflows/docker-publish.yml` 的 `Compute image tags` 步骤：

```bash
if [[ "${GITHUB_REF_TYPE}" == "tag" ]]; then
  echo "tags=${GITHUB_REF_NAME} latest" >> "$GITHUB_OUTPUT"   # v1.0.0 -> "v1.0.0 latest"
else
  echo "tags=${GITHUB_REF_NAME}-${GITHUB_SHA::7}" >> "$GITHUB_OUTPUT"  # dev -> "dev-abc1234"
fi
```

| 触发来源 | 产出的 tag | 是否移动 |
|---|---|---|
| push `dev` | `dev-<7 位短 commit hash>`，如 `dev-ffe27b1` | ❌ 不可变 |
| push tag `v1.0.0` | `v1.0.0` **和** `latest` | `v1.0.0` 不可变；`latest` **移动** |
| 手动触发 | 同「push dev」（非 tag 走 else 分支） | ❌ 不可变 |

**关键语义**：`latest` 只在**发版（tag）**时被覆盖，dev 的日常提交不会污染它。因此 `latest` = 最新正式版。

> 目前没有会移动的 `dev` tag。若要「一把梭部署最新 dev」，需要给 dev 分支额外推一个 `dev` 移动 tag（见 §5.6）。

### 2.3 镜像构建（`frontend/Dockerfile`）

多阶段构建，最终只保留 runner 阶段：

| 阶段 | 作用 | 关键动作 |
|---|---|---|
| `deps` | 安装完整依赖（含 devDependencies，构建期需要） | `npm ci` |
| `builder` | 执行 `next build`，注入 `NEXT_PUBLIC_API_BASE` | `COPY --from=deps node_modules` → `npm run build` |
| `runner` | 只保留 standalone 产物，非 root 运行 | 拷贝 `.next/standalone` + `.next/static` + `public` |

工作流里对 action 的传参：

```yaml
      - name: Build image
        id: build
        uses: redhat-actions/buildah-build@v3
        with:
          image: ${{ secrets.ALIYUN_NAMESPACE }}/qsg-monitor-frontend   # 注意：不含 registry 主机
          tags: ${{ steps.meta.outputs.tags }}
          context: ./frontend
          dockerfiles: frontend/Dockerfile   # 相对仓库根的路径，必须显式指定
          build-args: |
            NEXT_PUBLIC_API_BASE=${{ secrets.NEXT_PUBLIC_API_BASE }}
```

两个易踩的点：

- **`image` 不带 registry 主机**。主机由下一步 `push-to-registry` 的 `registry` 参数拼上；写进 `image` 会变成 `主机/主机/命名空间/仓库` 双重前缀，推送失败。
- **`dockerfiles` 必须显式传**。本 action 不会自动探测 `context` 下的 Dockerfile，不传会走「scratch 构建」分支并报 `Input required and not supplied: base-image`。其解析顺序是：先按仓库根相对路径找，再按 `context` 相对路径找。

### 2.4 推送逻辑

```yaml
      - name: Push to Aliyun ACR
        uses: redhat-actions/push-to-registry@v3
        with:
          image: ${{ steps.build.outputs.image }}
          tags: ${{ steps.build.outputs.tags }}
          registry: ${{ secrets.ALIYUN_REGISTRY }}
          username: ${{ secrets.ALIYUN_USERNAME }}
          password: ${{ secrets.ALIYUN_PASSWORD }}
```

最终镜像地址 = `ALIYUN_REGISTRY` + `/` + `ALIYUN_NAMESPACE` + `/qsg-monitor-frontend` + `:` + tag。

### 2.5 需要的 GitHub Secrets

在仓库 Settings → Secrets and variables → Actions 配置：

| Secret | 含义 | 示例 |
|---|---|---|
| `ALIYUN_REGISTRY` | ACR 实例**域名**（不含 `https://`、不含结尾 `/`） | `hlib-test-260528-registry.cn-wulanchabu.cr.aliyuncs.com` |
| `ALIYUN_NAMESPACE` | ACR 命名空间 | `quant-next` |
| `ALIYUN_USERNAME` | registry 登录用户名 | `danihua` |
| `ALIYUN_PASSWORD` | ACR **固定密码**（不是阿里云账号登录密码） | 控制台「访问凭证」设置 |
| `NEXT_PUBLIC_API_BASE` | 前端后端 API 基地址（**构建期**注入） | `http://39.101.1.234:8001` |

> `NEXT_PUBLIC_API_BASE` 不是敏感值，但因为它必须在**构建时**存在，放 Secret 最方便（`build-args` 里引用）。详见 `docs/api_base_config_fix.md`。

### 2.6 ACR 企业版的前提条件

`*-registry.cn-<region>.cr.aliyuncs.com` 形态是 **ACR 企业版实例**（区别于个人版 `crpi-*.personal.cr.aliyuncs.com`）：

1. 必须先创建**命名空间**（如 `quant-next`）和其下的**镜像仓库**（如 `qsg-monitor-frontend`）——企业版不会因 push 自动创建。
2. 必须开启实例的**公网访问**，否则 GitHub Actions 与 ECS 都连不上（表现为超时）。
3. 登录密码来自实例的「访问凭证」**固定密码**。

---

## 3. 镜像规格

实测（`dev-ffe27b1`，2026-09-22）：

| 项 | 值 |
|---|---|
| 基础镜像 | `node:20-alpine` |
| 大小 | 219 MB，8 层 |
| 运行用户 | `nextjs`（uid/gid 1001，**非 root**） |
| 工作目录 | `/app` |
| 端口 | `3000`（`PORT=3000`、`HOSTNAME=0.0.0.0`、`NODE_ENV=production`） |
| 启动命令 | `node server.js`（Next.js standalone） |

镜像内实际内容：

```
/app
├── server.js            6.5K   Next standalone 入口
├── .next/               2.2M
│   ├── server/          1.0M   服务端编译产物
│   ├── static/          1.1M   客户端 JS/CSS
│   └── routes-manifest.json    /api/* 的反向代理目标烘焙在这里
├── node_modules/        79M    仅运行时用到的依赖（Next 自动追踪裁剪）
├── public/              空
├── .env.production      NEXT_PUBLIC_API_BASE=...
└── package.json
```

**不含**：`.tsx` 源码、devDependencies、npm/next CLI、构建工具、git 历史。

### 3.1 后端地址是构建期烘焙的

`NEXT_PUBLIC_API_BASE` 被写进两处（可用 `podman inspect` / grep 验证）：

1. **客户端**：`.next/static` 的 JS 里内联了该地址；
2. **服务端**：`.next/routes-manifest.json` 里 `/api/:path*` → `<地址>/:path*` 的 rewrite。

因此：

```bash
# ❌ 无效：运行时环境变量不会改变已构建的 bundle
podman run -e NEXT_PUBLIC_API_BASE=http://新地址:8001 ...

# ✅ 唯一正确做法：重新构建镜像（CI 改 secret 后触发，或本地 podman build --build-arg）
```

---

## 4. 部署逻辑

### 4.1 ACR 坐标

```
registry : hlib-test-260528-registry.cn-wulanchabu.cr.aliyuncs.com
namespace: quant-next
image    : qsg-monitor-frontend
完整地址 : <registry>/<namespace>/qsg-monitor-frontend:<tag>
```

### 4.2 `scripts/deploy.sh` 做的事

脚本是普通 shell 脚本，**手动执行一次**即可完成部署：

```bash
podman pull  "$FULL"                       # ① 先从 ACR 拉取（失败→set -e 退出，旧容器不受影响）
DIGEST=$(podman inspect "$FULL" ...)        #    记录本次解析到的 digest（便于精确回滚）
podman rm -f "$NAME"                        # ② 停止并删除旧容器
podman run -d --name "$NAME" \
  -p "${PORT}:3000" -e PORT=3000 -e HOSTNAME=0.0.0.0 \
  --restart=always "$FULL"                  # ③ 创建并后台启动新容器
podman image prune -f                       # ④ 清理悬空层（不加 -a，保留带 tag 的旧版本）
```

设计要点：

- **先 pull 再 rm**：下载期间旧容器继续服务；pull 失败则脚本退出，不会停掉现有服务。真正的停机只有「换容器」的几秒钟。
- **`--pull=missing` 默认策略**：`podman run` 不会重新联网；所以必须先 `podman pull`，否则本地旧 tag 会被复用（stale）。
- **digest 记录**：移动 tag（`latest`）会被新发版覆盖，脚本每次打印并把 `时间 镜像 digest` 追加到 `~/.qsg-deploy-history.log`，用于精确定位/回滚。

### 4.3 容器生命周期

`podman run -d` 返回后，容器由 podman/conmon 托管：

```
podman run（客户端，已退出）
   └─ conmon            容器看护进程（日志、退出码、重启）
        └─ crun → node server.js   容器内 PID 1
```

- **进程崩溃** → `--restart=always` + conmon 自动拉起。
- **宿主重启后容器恢复** → 由用户级 systemd 单元 `podman-restart.service` 在开机时 `podman start` 所有带重启策略的容器。前置条件是：
  ```bash
  systemctl --user is-enabled podman-restart.service   # 需为 enabled
  loginctl show-user "$USER" -p Linger                 # 需为 Linger=yes
  ```
- **宿主重启后自动取最新镜像** → ❌ 不会。`podman-restart.service` 只做 `start`，不重新 pull。需要额外机制（见 §5.5）。

### 4.4 首次登录

私有仓库必须先登录（之后凭据缓存在 `$XDG_RUNTIME_DIR/containers/auth.json`）：

```bash
podman login hlib-test-260528-registry.cn-wulanchabu.cr.aliyuncs.com -u danihua
# 密码 = ACR 访问凭证的固定密码
```

### 4.5 端口

容器固定监听 `3000`，`deploy.sh` 默认映射宿主 `3001`（可用 `PORT=` 覆盖）。ECS 上 `3000` 目前由原有部署占用，因此容器默认用 `3001` 以避免冲突。

---

## 5. 使用方式

### 5.1 部署最新正式版 / 指定版本 / 回滚

```bash
cd scripts

./deploy.sh                 # 不传参 = latest（最新正式版）
./deploy.sh v1.0.0          # 指定发版 tag
./deploy.sh dev-ffe27b1     # 指定某个 dev 构建

PORT=3002 ./deploy.sh       # 覆盖宿主端口
./deploy.sh                 # 再次执行即「拉最新后重建容器」
```

> ⚠️ 在打出第一个 `v*.*.*` tag 之前，ACR 里没有 `latest`，此时 `./deploy.sh` 会因 `podman pull` 404 而报错退出（不会影响正在运行的容器）。

### 5.2 等价的纯 podman 命令

```bash
REG=hlib-test-260528-registry.cn-wulanchabu.cr.aliyuncs.com
IMG=$REG/quant-next/qsg-monitor-frontend:latest

podman login $REG -u danihua
podman pull "$IMG"
podman rm -f qsg-frontend
podman run -d --name qsg-frontend -p 3001:3000 --restart=always "$IMG"

# 运行一个临时实例做验证（不占正式容器名）
podman run --rm -p 18080:3000 "$IMG"
```

### 5.3 日志与排障

```bash
podman logs -f qsg-frontend            # 跟随日志
podman exec -it qsg-frontend sh        # 进容器
podman ps -a --filter name=qsg-frontend
podman inspect qsg-frontend --format '{{.State.Status}} {{.State.Pid}}'
podman inspect qsg-frontend --format '{{.HostConfig.RestartPolicy.Name}}'   # always
curl -I http://127.0.0.1:3001/board    # 应返回 200（/ 会 307 跳转）
```

### 5.4 更换后端地址（必须重新构建）

1. 更新 GitHub Secret `NEXT_PUBLIC_API_BASE`；
2. 触发 workflow（推 `dev` 或发版），产出新镜像；
3. `./deploy.sh <新 tag>`。

本地构建调试时：

```bash
cd frontend
podman build --build-arg NEXT_PUBLIC_API_BASE=http://39.101.1.234:8001 -t qsg-monitor-frontend:local .
```

### 5.5 让机器重启后也自动更新到最新

方案 A：systemd timer 定时执行部署脚本

```ini
# /etc/systemd/system/qsg-deploy.service
[Unit]
Description=Deploy latest Qsg frontend
[Service]
Type=oneshot
User=liuhong
WorkingDirectory=/home/liuhong/Qsg_Monitor/scripts
ExecStart=/home/liuhong/Qsg_Monitor/scripts/deploy.sh
```

```ini
# /etc/systemd/system/qsg-deploy.timer
[Unit]
Description=Poll latest Qsg frontend image
[Timer]
OnBootSec=1min
OnUnitActiveSec=5min
[Install]
WantedBy=timers.target
```

```bash
systemctl daemon-reload && systemctl enable --now qsg-deploy.timer
```

方案 B：Quadlet + podman 自带更新器（由 podman 比对 digest 更新，不跑部署脚本）

```ini
# /etc/containers/systemd/qsg-frontend.container
[Container]
Image=hlib-test-260528-registry.cn-wulanchabu.cr.aliyuncs.com/quant-next/qsg-monitor-frontend:latest
PublishPort=3001:3000
AutoUpdate=registry
[Install]
WantedBy=default.target
```

```bash
systemctl daemon-reload && systemctl start qsg-frontend
systemctl enable --now podman-auto-update.timer
podman auto-update --dry-run
```

### 5.6 可选：为 dev 增加移动 tag

若希望测试环境用 `./deploy.sh dev` 一把梭部署最新 dev 构建，把 workflow 的 tag 计算改成：

```bash
else
  # dev -> "dev-abc1234 dev"（后者是会移动的别名，始终指向最新）
  echo "tags=${GITHUB_REF_NAME}-${GITHUB_SHA::7} ${GITHUB_REF_NAME}" >> "$GITHUB_OUTPUT"
fi
```

并把 `deploy.sh` 的默认值改为 `TAG="${1:-dev}"`。代价是失去「不传参 = 正式版」的语义，且 `dev` 为移动 tag 不可复现——因此默认保持当前的「`latest` = 正式版」方案。

---

## 6. 版本定位与回滚

| 目标 | 做法 |
|---|---|
| 回到某个发版 | `./deploy.sh v0.9.3` |
| 回到某个 dev 构建 | `./deploy.sh dev-<sha>` |
| 回到 `latest` 曾经指向的精确版本 | 查 `~/.qsg-deploy-history.log` 里的 digest，用 `podman run ...<IMAGE>@sha256:<digest>`；或直接在 ACR 控制台按 digest 重新打 tag |
| 看某 tag 当前指向哪个 digest | `podman inspect <FULL> --format '{{.Digest}}'` / `podman images --digests` |
| 跨机离线迁移 | `podman save <FULL> -o qsg-frontend.tar` → `podman load -i qsg-frontend.tar` |

---

## 7. 常见问题

| 现象 | 原因 / 处理 |
|---|---|
| Actions 里 `push-to-registry` 报 `unauthorized` | `ALIYUN_PASSWORD` 填成了阿里云登录密码；应为 ACR **固定密码** |
| Actions 里 push 超时 | ACR 企业版未开启公网访问，或 `ALIYUN_REGISTRY` 带了 `https://`/结尾 `/` |
| 构建报 `Input required and not supplied: base-image` | workflow 未显式传 `dockerfiles`，action 进了 scratch 分支 |
| 镜像地址变成 `主机/主机/...` | 把 registry 主机写进了 `buildah-build` 的 `image` |
| 前端请求打到 `localhost:8001` | 构建时没拿到 `NEXT_PUBLIC_API_BASE`；该值只在构建期生效，需重新构建 |
| `./deploy.sh` 报 404 | 目标 tag 不存在（如尚未发版时的 `latest`）；先发版或指定已有 tag |
| 改了代码但容器行为没变 | 移动 tag 未更新，或 `podman pull` 被跳过；`deploy.sh` 已保证先 pull |
| 宿主重启后容器没起来 | `podman-restart.service` 未 enable，或用户未 `Linger=yes` |
| 宿主重启后容器是旧版 | 预期行为；开机只 `start` 不 pull，需 §5.5 的更新机制 |

---

## 8. 范围之外

- **后端（`service/`）**：目前不做镜像，仍以 Python 进程方式部署（见 `docs/operations_manual.md`、`scripts/qsg-service.sh`）。
- **signal-code-spec / qsg-aggregation**：独立仓库，与本镜像无关。
