# 将 limit_up 策略计算耦合进 FastAPI service 进程

**状态**：superseded（已废止，2026-10-18）；进程内打分实现已于 2026-12-05 **删除**（代码不再保留，仅存本记录）

> 本 ADR 保留为历史记录，不再作为实现依据。
>
> 最终方案见：
> [`docs/design/score/scoring-runtime-version-switch-design.md`](../design/score/scoring-runtime-version-switch-design.md)
>
> 新方案将实时打分迁移到独立 Python Runner，由 supervisor 管理因子进程、Python Runner 和共享内存。FastAPI 只负责控制面、任务、日志和正式结果消费。

ADR-0002 已允许策略计算任务与 Qsg_Monitor 服务同进程耦合部署，或独立部署。2026-10-10 针对 `limit_up` 打分链路做出具体选择：删除独立 score worker，把 `ScoreEngine` 和本地解压的 `limit_up` 模型放入 FastAPI service 进程执行，以简化调用链、降低进程间通信和模型加载成本。

这个选择的部署前提是：该 FastAPI service 实例必须与 hlib / 聚合层共享内存同 ECS。它不改变 Qsg_Monitor 服务一般不要求与 hlib 同实例的部署原则，也不意味着所有服务实例都可以直接读共享内存。

代价是 pandas / numpy / xgboost 与模型内存进入 service 进程，模型异常可能影响服务稳定性。缓解措施：启动后后台预加载、失败只降级打分链路、推理放 worker thread、按 interval 节流、使用 signature / board pool 去重和 single-flight 锁。若后续模型规模或稳定性要求超出进程内形态，再回退到独立策略计算任务。
