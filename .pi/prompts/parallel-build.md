---
description: 按仓库边界把任务拆给 rust-agg / python-svc / frontend 并行执行
---
使用 subagent 工具的 parallel 模式（tasks 数组，agentScope: "both"）并行执行以下任务：$@

先自行拆解，再并行派发：
1. 涉及 qsg-aggregation（Rust 聚合层/调度器/策略计算任务/数据同步任务）→ 派给 `rust-agg`
2. 涉及 service/（FastAPI 服务）→ 派给 `python-svc`
3. 涉及 frontend/（Next.js）→ 派给 `frontend`

约束：
- 若任务涉及 signal-code-spec 或消费契约层改动，先暂停并提示"契约未定，需先定契约"，不要并行开工。
- 若已建立 git worktree，把每个 task 的 cwd 指向对应 worktree。
- 收尾汇总各子代理产出，并指出哪些部分需要 reviewer 复核。
