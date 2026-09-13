# API_BASE 环境变量配置问题根因分析与修复

**日期**: 2026-09-14 02:15  
**问题**: "无回放数据" 反复出现  
**根因**: 前端 API_BASE 配置错误

---

## 🐛 问题根因

### 现象
- 后端有数据：`GET /quote/mode` 返回 `available_dates: ["20260911", ...]`
- 前端显示："无回放数据"
- 反复出现，修复后又复发

### 根本原因

**前端默认 API_BASE 配置错误**:
```typescript
// frontend/lib/authClient.ts
const API_BASE = process.env.NEXT_PUBLIC_API_BASE || 'http://localhost:8000';
                                                        ^^^^^^^^^^^^^^^^
                                                        错误：应该是 8001
```

**后端实际端口**:
- dev: `http://localhost:8001`
- main: `http://localhost:8010`

**前端请求流程**:
```
浏览器 → authFetch('/quote/mode')
       → fetch(`${API_BASE}/quote/mode`)
       → fetch('http://localhost:8000/quote/mode')  ← 错误端口！
       → 连接失败
       → catch { /* 忽略 */ }
       → state = null
       → available_dates = []
       → 显示 "无回放数据"
```

---

## 🔍 为什么反复出现？

### 1. 环境变量被编译进代码
Next.js 在**构建时**将 `NEXT_PUBLIC_*` 环境变量编译进静态代码：
```
npm run build  →  读取 .env.production  →  编译进 .next/
```

### 2. 运行时环境变量无效
systemd 服务中设置的环境变量**不会**影响已编译的代码：
```bash
# ~/.config/systemd/user/qsg-dev-frontend.service
Environment=NEXT_PUBLIC_API_BASE=http://39.101.1.234:8001  ← 运行时无效！
```

### 3. 缺少构建时配置
之前没有 `.env.production` 文件，构建时使用默认值：
```
构建时：没有 .env.production → 使用默认 localhost:8000
运行时：设置环境变量 → 无效（已编译）
结果：前端访问错误端口 → 无回放数据
```

---

## ✅ 完整解决方案

### 1. 创建环境变量配置文件

#### 开发环境
**文件**: `frontend/.env.local`
```bash
# 本地开发环境（npm run dev）
NEXT_PUBLIC_API_BASE=http://localhost:8001
```

#### 生产环境
**文件**: `frontend/.env.production`
```bash
# 生产环境（npm run build + npm start）
NEXT_PUBLIC_API_BASE=http://39.101.1.234:8001
```

### 2. 构建时显式传递环境变量

修改启动脚本，构建时传递环境变量：

**文件**: `scripts/qsg-service.sh`

```bash
# 构建前端（带环境变量）
build_frontend() {
    local env=$1
    local api_base=""
    
    if [[ "$env" == "main" ]]; then
        api_base="http://39.101.1.234:8010"
    elif [[ "$env" == "dev" ]]; then
        api_base="http://39.101.1.234:8001"
    fi
    
    cd "$REPO_ROOT/frontend"
    info "构建前端 (API_BASE=$api_base)..."
    
    # 显式传递环境变量
    NEXT_PUBLIC_API_BASE="$api_base" npm run build || {
        error "前端构建失败"
        exit 1
    }
}
```

### 3. 验证构建产物

构建后验证环境变量是否正确编译：

```bash
# 构建
cd /home/huajun/ai_projects/Qsg_Monitor/frontend
NEXT_PUBLIC_API_BASE=http://39.101.1.234:8001 npm run build

# 验证（检查编译后的代码）
grep -r "39.101.1.234:8001" .next/ | head -5
```

---

## 📋 修复步骤（立即执行）

### Step 1: 创建环境变量文件 ✅
```bash
# 已完成
cat frontend/.env.local
cat frontend/.env.production
```

### Step 2: 重新构建前端 ✅
```bash
cd frontend
NEXT_PUBLIC_API_BASE=http://39.101.1.234:8001 npm run build
```

### Step 3: 重启前端服务 ✅
```bash
systemctl --user restart qsg-dev-frontend.service
```

### Step 4: 验证
```bash
# 1. 访问前端
curl http://localhost:3001

# 2. 浏览器访问
http://39.101.1.234:3001/monitor

# 3. 检查 QuoteModeBar 是否显示日期列表
```

---

## 🎯 验证清单

### 后端验证
```bash
curl http://localhost:8001/quote/mode | jq .available_dates
# 应该返回: ["20260911", "20260910", ...]
```

### 前端验证
1. 打开浏览器: http://39.101.1.234:3001/monitor
2. 打开开发者工具 Network 标签
3. 查看请求: 
   - ✅ 应该看到: `http://39.101.1.234:8001/quote/mode`
   - ❌ 不应该是: `http://localhost:8000/quote/mode`
4. QuoteModeBar 日期下拉框:
   - ✅ 应该显示: 20260911, 20260910, ...
   - ❌ 不应该显示: "无回放数据"

---

## 🔧 长期预防措施

### 1. 启动脚本改进

在 `qsg-service.sh` 的 `start()` 函数中添加构建检查：

```bash
start() {
    local env=$1
    
    # 检查是否需要重新构建
    if should_rebuild_frontend "$env"; then
        warn "检测到环境变量变更，重新构建前端..."
        build_frontend "$env"
    fi
    
    # 启动服务...
}
```

### 2. 添加配置验证

在启动前验证环境变量：

```bash
verify_config() {
    local env=$1
    local expected_api_base=""
    
    if [[ "$env" == "dev" ]]; then
        expected_api_base="http://39.101.1.234:8001"
    elif [[ "$env" == "main" ]]; then
        expected_api_base="http://39.101.1.234:8010"
    fi
    
    # 检查 .env.production
    local actual_api_base=$(grep NEXT_PUBLIC_API_BASE frontend/.env.production | cut -d= -f2)
    
    if [[ "$actual_api_base" != "$expected_api_base" ]]; then
        error "环境变量配置错误！"
        error "期望: $expected_api_base"
        error "实际: $actual_api_base"
        exit 1
    fi
}
```

### 3. 文档化构建流程

在 `docs/deployment.md` 中添加：

```markdown
## 前端构建注意事项

⚠️ **重要**: Next.js 在构建时编译环境变量，运行时无法修改！

### 正确的构建流程

1. 修改 `.env.production` 文件
2. 重新构建: `NEXT_PUBLIC_API_BASE=<url> npm run build`
3. 重启服务: `systemctl --user restart qsg-dev-frontend.service`

### 错误的做法（无效）

❌ 只修改 systemd 环境变量
❌ 只重启服务而不重新构建
```

---

## 📊 问题总结

### 症状
- "无回放数据" 反复出现
- 后端有数据，前端获取不到

### 根因
- 前端 API_BASE 默认值错误（8000 → 应该 8001）
- 缺少 `.env.production` 文件
- 环境变量在构建时编译，运行时设置无效

### 解决
- ✅ 创建 `.env.local` 和 `.env.production`
- ✅ 构建时显式传递环境变量
- ✅ 重新构建前端
- ✅ 重启服务

### 预防
- 启动脚本自动检查并重新构建
- 配置验证
- 文档化构建流程

---

## 🎉 修复状态

- [x] 创建环境变量文件
- [x] 重新构建前端
- [x] 重启前端服务
- [ ] 浏览器验证（需要人工确认）
- [ ] 更新启动脚本（可选）
- [ ] 添加配置验证（可选）

---

**修复完成！请在浏览器中验证 http://39.101.1.234:3001/monitor 是否显示回放日期！**
