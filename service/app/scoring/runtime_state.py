"""`runtime_state` 单例读写与激活事务（设计 §3.4、§8、§12.3）。

SQLite 是控制状态唯一权威来源。这里集中所有对单例行的写操作：

- `set_candidate`：候选链路启动后登记候选 release / 因子段 / 分数段；
- `activate`：确认切换的原子事务（§8 的 10 条赋值 + `activation_seq`/`generation` 自增）；
- `clear_candidate`：候选失败/取消/超时时清空候选指针；
- `force_state`：启动恢复（INTERRUPTED/DEGRADED）等运维路径。

`previous_release_id` 只在成功切换时更新为切换前的 `actual_release_id`，
这样回滚任务可以默认以它为基线（§9.1）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Any, Optional

from .control_db import transaction

SINGLETON_ID = 1

STATE_STOPPED = "STOPPED"
STATE_STARTING = "STARTING"
STATE_RUNNING = "RUNNING"
STATE_SWITCHING = "SWITCHING"
STATE_DEGRADED = "DEGRADED"
STATE_FAILED = "FAILED"

RUNTIME_STATES: frozenset[str] = frozenset(
    {STATE_STOPPED, STATE_STARTING, STATE_RUNNING, STATE_SWITCHING, STATE_DEGRADED, STATE_FAILED}
)

#: 允许通过 `update_state` 直接写入的列（其余列由事务性 API 负责）。
MUTABLE_FIELDS: tuple[str, ...] = (
    "desired_release_id",
    "actual_release_id",
    "candidate_release_id",
    "previous_release_id",
    "active_task_id",
    "active_factor_segment",
    "candidate_factor_segment",
    "active_score_segment",
    "candidate_score_segment",
    "activation_seq",
    "generation",
    "state",
)

READ_FIELDS: tuple[str, ...] = ("singleton_id",) + MUTABLE_FIELDS + ("updated_at",)


class RuntimeStateError(ValueError):
    """运行状态写入非法（未知字段/状态/候选与目标不一致）。"""


@dataclass(frozen=True)
class RuntimeState:
    singleton_id: int
    desired_release_id: Optional[str]
    actual_release_id: Optional[str]
    candidate_release_id: Optional[str]
    previous_release_id: Optional[str]
    active_task_id: Optional[str]
    active_factor_segment: Optional[str]
    candidate_factor_segment: Optional[str]
    active_score_segment: Optional[str]
    candidate_score_segment: Optional[str]
    activation_seq: int
    generation: int
    state: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "RuntimeState":
        return cls(**{name: row[name] for name in READ_FIELDS})

    def as_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in READ_FIELDS}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def get_runtime_state(conn: sqlite3.Connection) -> RuntimeState:
    row = conn.execute(
        "SELECT {} FROM runtime_state WHERE singleton_id = ?".format(
            ", ".join(READ_FIELDS)
        ),
        (SINGLETON_ID,),
    ).fetchone()
    if row is None:
        raise RuntimeStateError("runtime_state 缺少单例行（先执行 init_control_db）")
    return RuntimeState.from_row(row)


def update_state(conn: sqlite3.Connection, **fields: Any) -> RuntimeState:
    """按列更新可写字段（不涉及 `activation_seq`/`generation` 的自增语义）。"""
    unknown = set(fields) - set(MUTABLE_FIELDS)
    if unknown:
        raise RuntimeStateError(f"不可写字段：{', '.join(sorted(unknown))}")
    if "state" in fields and fields["state"] not in RUNTIME_STATES:
        raise RuntimeStateError(f"未知运行状态：{fields['state']}")
    if not fields:
        return get_runtime_state(conn)
    assignments = ", ".join(f"{name} = ?" for name in fields)
    values = list(fields.values()) + [_now(), SINGLETON_ID]
    with transaction(conn):
        conn.execute(
            f"UPDATE runtime_state SET {assignments}, updated_at = ? "
            "WHERE singleton_id = ?",
            values,
        )
    return get_runtime_state(conn)


def set_candidate(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    release_id: str,
    factor_segment: Optional[str] = None,
    score_segment: Optional[str] = None,
) -> RuntimeState:
    """登记候选链路；`candidate_factor_segment`/`candidate_score_segment` 幂等覆盖。"""
    with transaction(conn):
        conn.execute(
            """UPDATE runtime_state
               SET candidate_release_id = ?, active_task_id = ?,
                   candidate_factor_segment = COALESCE(?, candidate_factor_segment),
                   candidate_score_segment = COALESCE(?, candidate_score_segment),
                   desired_release_id = ?, updated_at = ?
               WHERE singleton_id = ?""",
            (release_id, task_id, factor_segment, score_segment, release_id, _now(), SINGLETON_ID),
        )
    return get_runtime_state(conn)


def clear_candidate(conn: sqlite3.Connection, *, keep_active_task: bool = False) -> RuntimeState:
    """清空候选指针（候选失败/取消/超时）。

    `desired_release_id` 一并回落为 `actual_release_id`：候选意图作废后，
    期望版本必须重新等于现役版本，否则 `_is_active_success` 会把现役正式链
    误判为“非期望链路”，purge 保护随之失效（见 chain_registry）。
    """
    with transaction(conn):
        conn.execute(
            """UPDATE runtime_state
               SET candidate_release_id = NULL,
                   candidate_factor_segment = NULL,
                   candidate_score_segment = NULL,
                   desired_release_id = actual_release_id,
                   active_task_id = CASE WHEN ? THEN active_task_id ELSE NULL END,
                   updated_at = ?
               WHERE singleton_id = ?""",
            (1 if keep_active_task else 0, _now(), SINGLETON_ID),
        )
    return get_runtime_state(conn)


def restore_active_task_id(conn: sqlite3.Connection) -> Optional[str]:
    """把 `active_task_id` 还原为现役 release 的归属任务（取消/失败收口后调用）。

    `set_candidate` 会把 `active_task_id` 指向候选任务；候选作废后必须回退到
    `actual_release_id` 对应的成功任务，否则：

    - supervisor autostart 会拿废弃任务去起正式链（lifecycle：`state.active_task_id`）；
    - `chain_registry._is_active_success` 会对现役链返回 False，purge 保护失效。

    找不到归属任务（例如从未成功切换过）时置 NULL。
    """
    row = conn.execute(
        "SELECT actual_release_id FROM runtime_state WHERE singleton_id = ?",
        (SINGLETON_ID,),
    ).fetchone()
    actual = row[0] if row is not None else None
    task_id: Optional[str] = None
    if actual:
        found = conn.execute(
            "SELECT task_id FROM workflow_tasks "
            "WHERE target_release_id = ? AND status = 'SUCCEEDED' "
            "ORDER BY updated_at DESC LIMIT 1",
            (actual,),
        ).fetchone()
        task_id = found[0] if found is not None else None
    with transaction(conn):
        conn.execute(
            "UPDATE runtime_state SET active_task_id = ?, updated_at = ? WHERE singleton_id = ?",
            (task_id, _now(), SINGLETON_ID),
        )
    return task_id


def activate(
    conn: sqlite3.Connection,
    *,
    release_id: str,
    task_id: Optional[str],
    factor_segment: Optional[str] = None,
    score_segment: Optional[str] = None,
    on_activated: Optional[Callable[[], None]] = None,
) -> RuntimeState:
    """确认切换的原子事务（设计 §8）。

    前置：`release_id` 必须等于当前 `candidate_release_id`（若已登记），防止
    候选进程还在跑 A 版本却被切到 B 版本。段指针按对象优先，其次用已登记的
    `candidate_*_segment`，最后由调用方显式传入。
    """
    current = get_runtime_state(conn)
    if current.candidate_release_id and current.candidate_release_id != release_id:
        raise RuntimeStateError(
            f"候选 release 不一致：candidate={current.candidate_release_id} target={release_id}"
        )
    factor_segment = factor_segment or current.candidate_factor_segment
    score_segment = score_segment or current.candidate_score_segment
    if not factor_segment or not score_segment:
        raise RuntimeStateError("切换需要正式的因子段与分数段名")

    now = _now()
    with transaction(conn):
        conn.execute(
            """UPDATE runtime_state SET
                 previous_release_id = actual_release_id,
                 actual_release_id = ?,
                 desired_release_id = ?,
                 candidate_release_id = NULL,
                 candidate_factor_segment = NULL,
                 candidate_score_segment = NULL,
                 active_task_id = ?,
                 active_factor_segment = ?,
                 active_score_segment = ?,
                 activation_seq = activation_seq + 1,
                 generation = generation + 1,
                 state = ?,
                 updated_at = ?
               WHERE singleton_id = ?""",
            (
                release_id,
                release_id,
                task_id,
                factor_segment,
                score_segment,
                STATE_RUNNING,
                now,
                SINGLETON_ID,
            ),
        )
        # 与激活同一事务：任务标记成功/步骤收尾要么一起提交，要么一起回滚（P4-06）
        if on_activated is not None:
            on_activated()
    return get_runtime_state(conn)


def force_state(conn: sqlite3.Connection, state: str) -> RuntimeState:
    """运维/恢复路径：只改 `state`，不动版本指针。"""
    if state not in RUNTIME_STATES:
        raise RuntimeStateError(f"未知运行状态：{state}")
    return update_state(conn, state=state)


def activate_without_candidate(
    conn: sqlite3.Connection,
    *,
    release_id: str,
    factor_segment: str,
    score_segment: str,
) -> RuntimeState:
    """初始化/回滚兜底：没有候选链路时直接登记正式版本（仅限启动初始化）。"""
    now = _now()
    with transaction(conn):
        conn.execute(
            """UPDATE runtime_state SET
                 previous_release_id = actual_release_id,
                 actual_release_id = ?,
                 desired_release_id = ?,
                 active_factor_segment = ?,
                 active_score_segment = ?,
                 activation_seq = activation_seq + 1,
                 generation = generation + 1,
                 state = ?,
                 updated_at = ?
               WHERE singleton_id = ?""",
            (release_id, release_id, factor_segment, score_segment, STATE_RUNNING, now, SINGLETON_ID),
        )
    return get_runtime_state(conn)
