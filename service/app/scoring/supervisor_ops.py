"""激活切换期的 supervisor 编排（停旧正式链、候选转正）。

设计 §7.5/§8：确认切换不是"只翻数据库指针"——候选链路要被接管成正式链，
旧正式链要先停。所有进程动作都由 supervisor 执行（D6/D10）。
"""

from __future__ import annotations

import logging
import os
from typing import Optional

logger = logging.getLogger(__name__)


class SupervisorOpsError(RuntimeError):
    """切换期 supervisor 动作失败（调用方应中止切换，而不是继续翻指针）。"""


def promote_candidate(*, task_id: str, release_id: str) -> Optional[dict]:
    """把候选链路转正：停候选 Runner → 以 `role=main` 重启（因子宿主不重启）。

    返回 supervisor 报告的实际段名，供 `runtime_state.activate` 记指针。
    未配置 `QSG_SUPERVISOR_URL` 时返回 ``None``（单机/单测无 supervisor 形态），
    由调用方回退到已登记的候选段。
    """
    url = os.getenv("QSG_SUPERVISOR_URL")
    if not url:
        logger.info("scoring: 未配置 QSG_SUPERVISOR_URL，跳过候选转正")
        return None
    try:
        from ..supervisor.client import SupervisorClient

        result = SupervisorClient(url).promote(task_id, release_id=release_id)
    except Exception as exc:  # noqa: BLE001 - 一律转成切换失败，不吞
        raise SupervisorOpsError(f"候选链路转正失败：{exc}") from exc
    if not result.get("factor_segment") or not result.get("score_segment"):
        raise SupervisorOpsError(
            f"候选转正未返回段名：{sorted(result)}"
        )
    logger.info(
        "scoring: 候选链路已转正 task=%s 因子段=%s 分数段=%s（旧候选段回收 %s）",
        task_id,
        result["factor_segment"],
        result["score_segment"],
        len(result.get("purged") or []),
    )
    return result


def discard_candidate(task_id: str, *, purge: bool = True) -> list[str]:
    """停候选链并回收其段（任务永久失败/取消时调用）。

    失败收口不能只改数据库：候选因子宿主/Runner 会继续写段（80% 切段下
    ~0.9GB/h），且共享内存不会自己释放。找不到链路（没起过/已停）不算错。
    返回被回收的段名；supervisor 不可用时返回 ``[]`` 并只告警。
    """
    url = os.getenv("QSG_SUPERVISOR_URL")
    if not url:
        return []
    try:
        from ..supervisor.client import SupervisorClient, SupervisorClientError

        client = SupervisorClient(url)
        try:
            result = client.stop_chain(task_id, "candidate", purge=purge)
        except SupervisorClientError as exc:
            if exc.status != 404:
                raise
            # 转正中途失败（promote 成功但 activate 失败）时链已是 main 角色而任务
            # 未成功：这种 main 链没有指针引用，同样按孤儿回收。
            result = client.stop_chain(task_id, "main", purge=purge)
    except SupervisorClientError as exc:
        if exc.status == 404:
            return []
        logger.warning("scoring: 停止候选链失败 task=%s：%s", task_id, exc)
        return []
    except Exception as exc:  # noqa: BLE001 - 收口不能反向把任务搞挂
        logger.warning("scoring: 停止候选链异常 task=%s：%s", task_id, exc)
        return []
    purged = list(result.get("purged") or [])
    logger.info("scoring: 已停候选链 task=%s，回收段 %d 个", task_id, len(purged))
    return purged


def stop_main_chains() -> list[str]:
    """停掉 supervisor 中所有 role=main 的链路（切换前，它们写的是上一代段）。

    候选链路不动：随后由 :func:`promote_candidate` 接管为正式链。
    """
    url = os.getenv("QSG_SUPERVISOR_URL")
    if not url:
        return []
    try:
        from ..supervisor.client import SupervisorClient

        stopped = SupervisorClient(url).stop_role("main")
        if stopped:
            logger.info("scoring: 已停止旧正式链：%s", stopped)
        return stopped
    except Exception as exc:  # noqa: BLE001
        logger.warning("scoring: 停止旧正式链失败：%s", exc)
        return []
