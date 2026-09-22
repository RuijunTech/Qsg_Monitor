# Qsg_Monitor

打板/扫板日内交易的实时监控、机会提示、风险提示平台（面向外部付费交易客户）。

> 术语与边界见 `CONTEXT.md`，产品需求见 `docs/PRD.md`，技术方案见 `docs/plan_20260907.md`（取代 plan_20260902.md）。

## 仓库结构（两个代码库）

- **本仓库 `Qsg_Monitor/`**
  - `service/`：Qsg_Monitor 服务（Python/FastAPI）——鉴权 / 订阅过滤 / SSE 推送 / 提示历史 / AI 生成 / 历史回放 / Tushare 数据源
  - `frontend/`：Next.js 前端（独立页面形态优先）
  - `signal-code-spec/`：信号/策略代码三段式接口契约（Rust trait + Python Protocol）
  - `service/vendor/tushare_db/`：vendored 的 Tushare 打板专题数据下载/查询核心
- **`qsg-aggregation`**（独立仓库，部署单元与 hlib_rs 绑定）
  - 聚合层共享内存写入接口 + 调度器 + 信号/策略运行时 + 打板信号库

## 里程碑状态

| 里程碑 | 内容 | 状态 |
|---|---|---|
| M1 | Qsg_Monitor 服务骨架（FastAPI） | ✅ |
| M2 | 聚合层骨架 + mock 写入接口 smoke | ✅ |
| M3 | 调度器核心 + 信号/策略代码运行时 | ✅ |
| M4 | SSE 推送 + 订阅过滤 + 前端骨架 | ✅ |
| M5 | hlib_rs 真实共享内存接入 | 🟡 我方已完成（真实共享内存 + 文档 + 示例）；hlib_rs 侧集成已开 issue 移交（hlib_rs#1） |
| M6 | 补充数据源 | ✅（Tushare 已接入） |
| M7 | 信号/策略自定义生成（AI） | ✅ |
| M8 | 历史回放 | ✅（回放引擎 + 验证指标） |
| M9 | 打板领域信号库 | ✅（涨停/首板/连板信号） |

## 跨仓库契约

`signal-code-spec/` 是 Rust 侧（qsg-aggregation）与 Python 侧（service）的**唯一耦合点**：

- 三段式接口：`SignalCode` / `StrategyCode`（数据提取接口 → 处理逻辑 → 输出由调度器决定）
- 表达式形式：`ExpressionEngine` / `ExpressionSignal` / `ExpressionStrategy`
- 一致性验证：两端读同一份 `signal-code-spec/tests/fixtures/smoke.json`，产出必须一致

```bash
cd signal-code-spec/rust && cargo test          # Rust 侧
cd signal-code-spec/python && python3 -m unittest discover -s tests  # Python 侧
```

## 开发与测试

```bash
# service（Python）
cd service
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -q

# frontend（Next.js）
cd frontend && npm install && npm run build

# qsg-aggregation（Rust，独立仓库）
cd ../qsg-aggregation && cargo test
```

## 前端容器化（构建 / 推送 / 部署）

前端镜像由 GitHub Actions 构建并推送到阿里云 ACR，ECS 只拉取不构建。完整说明见 [`docs/frontend_container_ci_cd.md`](docs/frontend_container_ci_cd.md)；日常部署：

```bash
cd scripts && ./deploy.sh          # 不传参 = 部署 latest（最新正式版）
```

## 多 agent 协作

见 `AGENTS.md`：subagent 角色（scout / planner / worker / reviewer / rust-agg / python-svc / frontend / hlib-rs）与工作流（`/implement`、`/parallel-build` 等）。派发项目专用角色须传 `agentScope: "both"`。
