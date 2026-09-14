# Qsg_Monitor 项目上下文（所有 agent 共享）

> 本文件由 pi 启动时自动注入主 agent 与所有子代理（subagent）。
> 权威术语与边界定义见 `CONTEXT.md`（必读，尤其所有 `_Avoid_` 条目）。
> 产品需求见 `docs/PRD.md`；技术方案见 `docs/plan_20260907.md`（取代 `plan_20260902.md`）。

## 项目速览

打板/扫板日内交易的实时监控、机会提示、风险提示平台。两个代码库（见 plan_20260907.md 目录结构）：

- 本仓库 `Qsg_Monitor/`：`service/`（Python/FastAPI）+ `frontend/`（Next.js）+ `signal-code-spec/`（接口规范）
- 新仓库 `qsg-aggregation/`（Rust）：聚合层 + 调度器（同 ECS 形态）+ 策略计算任务 + 数据同步任务

里程碑 M1~M9 见 GitHub Milestones，实施顺序见 `docs/plan_20260907.md`。

## 多 agent 协作约定

1. 用 `subagent` 工具派发子任务，**必须传 `agentScope: "both"`**，否则发现不了 `.pi/agents/` 下的项目专用角色。
2. 可用角色：
   - 通用：`scout`（侦察）、`planner`（计划）、`worker`（实现）、`reviewer`（评审）
   - 项目专用：`rust-agg`（Rust 聚合层）、`python-svc`（FastAPI 服务）、`frontend`（前端）
3. 相互独立的任务用 `tasks` 并行（最多 8 个、4 并发）；有依赖的用 `chain` + `{previous}` 串联。
4. **契约**：信号/策略代码遵循 hlib_rs 的 `Signal` trait（on_tick/on_entrust/on_transaction/on_order_book_delta/on_bar/on_timer，有状态 `&mut self`，信号内部可用中间变量 + 增量算法维护状态）。signal-code-spec 三段式接口已废弃（保留目录为历史参考，不再作为契约）。数据流不变式：喂 hlib 的 tick/bar 序列回放/live 逐条一致，调度器只改节奏不改内容。
5. 多个 agent 写同一仓库时用 git worktree 隔离，最后各自分支 + PR 汇入 main。

## 工作流命令

- `/implement <任务>`：scout → planner → worker（完整实现）
- `/implement-and-review <任务>`：worker → reviewer → worker（实现 + 评审 + 修订）
- `/parallel-build <任务>`：按仓库边界拆给 rust-agg / python-svc / frontend 并行执行
