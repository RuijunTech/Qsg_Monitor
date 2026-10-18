"""打分运行时控制面（版本切换、任务编排、共享内存消费）。

模块划分见 `docs/design/score/scoring-runtime-version-switch-tasks.md` §1：

- `control_db`：控制库连接、DDL、迁移；
- `contracts`：因子输入 / 分数输出契约常量（Runner 与 FastAPI 共用）；
- `releases`：release manifest 结构与校验；
- 其余模块（workflow / runtime_state / supervisor_client ...）按任务清单逐步加入。
"""
