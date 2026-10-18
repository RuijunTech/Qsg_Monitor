"""supervisor 内的链路注册表（P0 编排接入）。

设计约束（D6/D10）：只有 supervisor 进程可以起停因子/Runner 进程、建删共享内存。
FastAPI 侧通过 `app.supervisor.client.SupervisorClient` 发 HTTP 命令，本模块
负责在 supervisor 进程内解析 release、准备路径并驱动 :class:`Chain`。

`ChainRegistry` 把解析、启动、停止、回收收拢在一个地方，便于测试注入
`spawn`/`ready_check`；HTTP 控制面只是它的一层薄封装。
"""

from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from ..scoring import layout, pyz, releases
from . import chain, segment_manager

logger = logging.getLogger(__name__)

ROLES = ("main", "candidate")


class ChainSpecError(ValueError):
    """链路请求参数不合法。"""


class ChainNotRunning(KeyError):
    def __init__(self, task_id: str, role: str) -> None:
        self.task_id = task_id
        self.role = role
        super().__init__(f"没有运行中的链路：task={task_id} role={role}")


def _as_int(value: Any, default: int, *, name: str) -> int:
    if value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ChainSpecError(f"{name} 必须是整数") from exc
    if parsed <= 0:
        raise ChainSpecError(f"{name} 必须为正数")
    return parsed


def _load_release(conn, release_id: str):
    row = conn.execute(
        "SELECT * FROM releases WHERE release_id = ?", (release_id,)
    ).fetchone()
    if row is None:
        raise ChainSpecError(f"release 不存在：{release_id}")
    factor_id = row["factor_release_id"]
    score_id = row["score_release_id"]
    factor_dir = layout.release_dir("factor", factor_id)
    score_dir = layout.release_dir("score", score_id)
    factor_path = factor_dir / releases.FACTOR_MANIFEST_FILENAME
    score_path = score_dir / releases.SCORE_MANIFEST_FILENAME
    combined_path = Path(row["manifest_path"])
    if not factor_path.is_file():
        raise ChainSpecError(f"因子 manifest 不存在：{factor_path}")
    if not score_path.is_file():
        raise ChainSpecError(f"打分 manifest 不存在：{score_path}")
    if not combined_path.is_file():
        raise ChainSpecError(f"组合 release manifest 不存在：{combined_path}")
    combined, factor, score = releases.load_release_bundle(
        factor_path, score_path, combined_path
    )
    return factor, score, factor_path, score_dir, combined


def _expanded_dir(score_dir: Path, score: releases.ScoreManifest) -> Path:
    """确保 `.pyz` 已解压；返回 expanded 目录。"""
    source = score_dir / score.pyz_file
    if not source.is_file():
        raise ChainSpecError(f"打分构件不存在：{source}")
    return pyz.extract_pyz(source, score.score_sha256)


def resolve_chain_params(
    conn,
    spec: Mapping[str, Any],
    *,
    factor_manifest: Optional[Path] = None,
    algorithm_path: Optional[Path] = None,
    expanded_path: Optional[Path] = None,
) -> chain.ChainParams:
    """把 ``{task_id, role, release_id, ...}`` 解析成完整的 `ChainParams`。"""
    task_id = str(spec.get("task_id") or "").strip()
    role = str(spec.get("role") or "").strip()
    release_id = str(spec.get("release_id") or "").strip()
    date = str(spec.get("date") or "").strip()
    if not task_id:
        raise ChainSpecError("task_id 不能为空")
    if role not in ROLES:
        raise ChainSpecError(f"role 必须是 {ROLES} 之一")
    if not release_id:
        raise ChainSpecError("release_id 不能为空")
    if not date:
        raise ChainSpecError("date 不能为空")

    try:
        factor_bin = chain.resolve_factor_bin(spec.get("factor_bin"))
    except chain.ChainError as exc:
        raise ChainSpecError(str(exc)) from exc

    factor, score, factor_path, score_dir, _combined = _load_release(conn, release_id)
    expanded = expanded_path or _expanded_dir(score_dir, score)

    seq = _as_int(spec.get("score_seq"), 1, name="score_seq")
    factor_segment = str(
        spec.get("factor_segment") or f"qsg_factors_{role}_{task_id}"
    )
    score_segment = str(
        spec.get("score_segment") or f"qsg_score_{role}_{task_id}_{seq}"
    )
    runtime_root = layout._root()
    return chain.ChainParams(
        task_id=task_id,
        role=role,
        release_id=release_id,
        factor_manifest=factor_manifest or factor_path,
        algorithm_path=algorithm_path or (score_dir / score.pyz_file),
        expanded_path=expanded,
        db_root=Path(str(spec.get("db_root") or "/data/qsg/mdbx")),
        date=date,
        supervisor_url=str(
            spec.get("supervisor_url")
            or os.getenv("QSG_SUPERVISOR_URL")
            or "http://127.0.0.1:8765"
        ),
        supervisor_token=str(
            spec.get("supervisor_token") or os.getenv("QSG_SUPERVISOR_TOKEN", "")
        ),
        factor_segment=factor_segment,
        score_segment=score_segment,
        score_segment_id=score_segment,
        factor_flink=runtime_root / "segments" / f"{factor_segment}.flink",
        score_path=segment_manager.shm_dir() / score_segment,
        runner_config_path=runtime_root / "runner" / task_id / "runner-config.json",
        log_dir=runtime_root / "logs",
        factor_slot_count=_as_int(
            spec.get("factor_slot_count"),
            chain.segment_manager.DEFAULT_SLOT_COUNT,
            name="factor_slot_count",
        ),
        factor_slot_size=_as_int(
            spec.get("factor_slot_size"),
            chain.segment_manager.DEFAULT_SLOT_SIZE,
            name="factor_slot_size",
        ),
        score_capacity=_as_int(spec.get("score_capacity"), 65536, name="score_capacity"),
        score_base_seq=_as_int(spec.get("score_base_seq"), 1, name="score_base_seq"),
        strategy_id=str(spec.get("strategy_id") or "limit_up"),
        factor_bin=factor_bin,
    )


class ChainRegistry:
    """supervisor 进程内的链路表；一个 `(task_id, role)` 只允许一条链路。"""

    def __init__(
        self,
        conn,
        *,
        spawn: Optional[Callable] = None,
        clock: Optional[Callable[[], float]] = None,
        ready_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        self.conn = conn
        self._spawn = spawn
        self._clock = clock
        self._ready_check = ready_check
        self.chains: dict[tuple[str, str], chain.Chain] = {}
        self._lock = threading.RLock()

    def _new_chain(self, params: chain.ChainParams) -> chain.Chain:
        kwargs = {}
        if self._spawn is not None:
            kwargs["spawn"] = self._spawn
        if self._clock is not None:
            kwargs["clock"] = self._clock
        return chain.Chain(self.conn, params, **kwargs)

    def start(self, spec: Mapping[str, Any], *, timeout: float = 60.0) -> dict:
        with self._lock:
            return self._start_locked(spec, timeout=timeout)

    def _start_locked(self, spec: Mapping[str, Any], *, timeout: float) -> dict:
        params = resolve_chain_params(self.conn, spec)
        key = (params.task_id, params.role)
        existing = self.chains.get(key)
        if existing is not None and existing.factor_process is not None:
            if existing.params.release_id != params.release_id:
                raise ChainSpecError(
                    f"链路已在运行且 release 不同：{existing.params.release_id} != {params.release_id}"
                )
            factor_alive = existing.factor_process.popen.poll() is None
            runner_alive = (
                existing.runner_process is not None
                and existing.runner_process.popen.poll() is None
            )
            if factor_alive and runner_alive:
                return existing.status()
            # 有进程退出：先收尾再按同一 release 重建
            existing.stop()
            self.chains.pop(key, None)

        chain_obj = self._new_chain(params)
        try:
            chain_obj.start(ready_timeout=timeout, ready_check=self._ready_check)
        except Exception:
            chain_obj.stop()
            self.chains.pop(key, None)
            raise
        self.chains[key] = chain_obj
        return chain_obj.status()

    def stop(self, task_id: str, role: str, *, purge: bool = False) -> dict:
        """停链；`purge=True` 时同时回收该任务本角色的段/配置（失败/取消收口）。"""
        with self._lock:
            chain_obj = self.chains.pop((task_id, role), None)
            if chain_obj is None:
                raise ChainNotRunning(task_id, role)
            chain_obj.stop()
            status = chain_obj.status()
            if purge:
                status["purged"] = self._purge_runtime_locked(chain_obj)
            return status

    def _is_active_success(self, task_id: str) -> bool:
        """该任务是否是"切换已成功"的现行正式链（其段不许被 purge）。"""
        try:
            row = self.conn.execute(
                "SELECT active_task_id, desired_release_id, actual_release_id "
                "FROM runtime_state WHERE singleton_id = 1"
            ).fetchone()
        except Exception:  # noqa: BLE001 - 表缺失时按非现役处理
            return False
        if row is None or row["active_task_id"] != task_id:
            return False
        return row["desired_release_id"] == row["actual_release_id"]

    def _purge_runtime_locked(self, chain_obj: chain.Chain) -> list[str]:
        """删掉一条已停链路的所有段与运行配置（不碰日志，供事后排查）。"""
        params = chain_obj.params
        if params.role == "main" and self._is_active_success(params.task_id):
            logger.warning(
                "拒绝清理现役正式链 task=%s 的段（切换已成功，purge 只用于收口失败/取消）",
                params.task_id,
            )
            return []
        try:
            removed = segment_manager.delete_task_segments(
                params.task_id, role=params.role, conn=self.conn
            )
        except segment_manager.SegmentError as exc:
            logger.warning("清理任务 %s 的段失败：%s", params.task_id, exc)
            removed = []
        # 转正后因子段仍沿用候选命名（`factor_process_name` 固定旧名），按角色
        # 前缀扫不到，这里按链路实际段名补删。
        for extra in (params.factor_segment, params.score_segment):
            if not extra:
                continue
            try:
                if segment_manager.delete_segment(extra, conn=self.conn):
                    removed.append(extra)
            except segment_manager.SegmentError as exc:
                logger.warning("清理段失败 %s：%s", extra, exc)
        for path in (params.factor_flink, params.runner_config_path):
            try:
                Path(path).unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:  # noqa: BLE001
                logger.warning("清理运行文件失败 %s：%s", path, exc)
        logger.info(
            "已清理任务 %s 的运行残留：段 %d 个（role=%s）",
            params.task_id,
            len(removed),
            params.role,
        )
        return removed

    def reap(self) -> list[dict]:
        with self._lock:
            return self._reap_locked()

    def _reap_locked(self) -> list[dict]:
        reaped: list[dict] = []
        for key, chain_obj in list(self.chains.items()):
            reaped.extend(chain_obj.reap())
            dead = chain_obj.factor_process is None or chain_obj.runner_process is None
            if dead:
                chain_obj.stop()
                self.chains.pop(key, None)
        return reaped

    def status(self) -> list[dict]:
        with self._lock:
            return [c.status() for c in self.chains.values()]

    def _next_score_segment(self, chain_obj: chain.Chain, *, role: str) -> dict:
        """按当前段 seq+1 建新分数段；只动链参数，不改 runtime_state。"""
        params = chain_obj.params
        seq = int(params.score_segment.rsplit("_", 1)[-1]) + 1
        segment = segment_manager.create_score_segment(
            role=role,
            task_id=params.task_id,
            seq=seq,
            release_id=params.release_id,
            capacity=params.score_capacity,
            base_seq=params.score_base_seq,
            conn=self.conn,
        )
        params.score_segment = segment.name
        params.score_segment_id = segment.name
        params.score_path = segment.path
        return {"score_segment": segment.name, "score_path": str(segment.path)}

    def rotate_score(self, task_id: str, role: str) -> dict:
        """80% 切段：建下一段并把链/控制库指针指过去（因子段不变）。"""
        with self._lock:
            chain_obj = self.chains.get((task_id, role))
            if chain_obj is None:
                raise ChainNotRunning(task_id, role)
            rotated = self._next_score_segment(chain_obj, role=role)
            with self.conn:
                if role == "main":
                    self.conn.execute(
                        "UPDATE runtime_state SET active_score_segment = ? WHERE singleton_id = 1",
                        (rotated["score_segment"],),
                    )
                else:
                    self.conn.execute(
                        "UPDATE runtime_state SET candidate_score_segment = ? WHERE singleton_id = 1",
                        (rotated["score_segment"],),
                    )
            rotated["purged"] = self._purge_old_score_segments(task_id, role)
            logger.info(
                "分数段切换到 %s（task=%s role=%s，回收 %s）",
                rotated["score_segment"],
                task_id,
                role,
                rotated["purged"],
            )
            return rotated

    def _purge_old_score_segments(self, task_id: str, role: str) -> list[str]:
        """只保留最近 N 个分数段（`QSG_SCORE_SEGMENT_KEEP`，默认 3）。

        80% 切段意味着每 ~30s 一个 8.4MB 段；不回收就是 ~0.9GB/h。正在被指针
        引用的段永不删（消费者可能还没过位点）。
        """
        try:
            keep_last = int(os.getenv("QSG_SCORE_SEGMENT_KEEP", "3"))
        except ValueError:
            keep_last = 3
        if keep_last < 1:
            return []
        row = self.conn.execute(
            "SELECT active_score_segment, candidate_score_segment "
            "FROM runtime_state WHERE singleton_id = 1"
        ).fetchone()
        protected = set()
        if row is not None:
            protected = {
                name
                for name in (row["active_score_segment"], row["candidate_score_segment"])
                if name
            }
        prefix = f"qsg_score_{role}_{task_id}_"
        names = sorted(
            (p.name for p in segment_manager.shm_dir().glob(f"{prefix}*")),
            key=lambda name: int(name.rsplit("_", 1)[-1]),
        )
        if len(names) <= keep_last:
            return []
        removed: list[str] = []
        for name in names[:-keep_last]:
            if name in protected:
                continue
            try:
                if segment_manager.delete_segment(name, conn=self.conn):
                    removed.append(name)
            except segment_manager.SegmentError:
                logger.warning("回收分数段失败：%s", name)
        return removed

    def promote(self, task_id: str, *, release_id: Optional[str] = None) -> dict:
        """候选转正：停候选 Runner → 以 role=main 重启（因子宿主不重启）。

        采用**角色迁移**而不是段改名/重建：因子宿主写的是同一个 release 的
        同一个 `/dev/shm` 表，重启它只会丢掉已累积的因子状态并重放行情。
        只有 Runner 的 `role` 写进了配置且参与心跳，必须换角色重启；为了给
        消费者一个干净的切换边界，同时滚动到一个 `qsg_score_main_*` 新段。

        幂等：已经是 main 且 release 一致时直接返回当前段。
        """
        with self._lock:
            existing = self.chains.get((task_id, "main"))
            if existing is not None:
                if release_id and existing.params.release_id != release_id:
                    raise ChainSpecError(
                        f"正式链路 release 不一致：{existing.params.release_id} != {release_id}"
                    )
                return self._promote_payload(existing, promoted=False)

            chain_obj = self.chains.get((task_id, "candidate"))
            if chain_obj is None:
                raise ChainNotRunning(task_id, "candidate")
            params = chain_obj.params
            if release_id and params.release_id != release_id:
                raise ChainSpecError(
                    f"候选链路 release 与目标不一致：{params.release_id} != {release_id}"
                )
            if chain_obj.factor_process is None or chain_obj.factor_process.popen.poll() is not None:
                raise ChainSpecError("候选因子进程未在运行，无法转正")

            # 1) 停候选 Runner（因子宿主保留：零重放、无数据缺口）
            if chain_obj.runner_process is not None:
                try:
                    chain_obj.manager.stop(chain_obj.runner_name)
                except Exception as exc:  # noqa: BLE001
                    raise ChainSpecError(f"停止候选 Runner 失败：{exc}") from exc
                chain_obj.runner_process = None

            # 2) 角色迁移：固定旧进程名（因子宿主不重启），Runner 用 main 名
            params.factor_process_name = chain_obj.factor_name
            params.runner_process_name = f"runner_main_{task_id}"
            params.role = "main"
            reading_segment = params.score_segment

            # 3) 切到新的 main 分数段，再以 role=main 写配置/起进程
            rotated = self._next_score_segment(chain_obj, role="main")
            layout.write_json(
                params.runner_config_path, params.runner_config().as_dict()
            )
            managed = chain_obj.manager.start(
                chain_obj._spec("runner", chain_obj.runner_name, params.runner_command())
            )
            chain_obj.runner_process = managed
            # 4) 因子宿主记账角色就地改 main（进程不重启）
            chain_obj.manager.update_role(chain_obj.factor_name, "main")

            # 5) 注册表换 key
            self.chains[(task_id, "main")] = chain_obj
            self.chains.pop((task_id, "candidate"), None)

            logger.info(
                "候选链路已转正 task=%s 因子段=%s 分数段=%s",
                task_id,
                params.factor_segment,
                rotated["score_segment"],
            )
            payload = self._promote_payload(chain_obj, promoted=True)
            payload["promoted"] = True
            payload["purged"] = self._purge_candidate_segments(
                task_id, keep={rotated["score_segment"], reading_segment}
            )
            return payload

    def _promote_payload(self, chain_obj: chain.Chain, *, promoted: bool) -> dict:
        params = chain_obj.params
        return {
            "task_id": params.task_id,
            "role": params.role,
            "release_id": params.release_id,
            "factor_segment": params.factor_segment,
            "score_segment": params.score_segment,
            "factor": chain_obj.manager.health(chain_obj.factor_name),
            "runner": chain_obj.manager.health(chain_obj.runner_name),
            "promoted": promoted,
        }

    def _purge_candidate_segments(self, task_id: str, *, keep: set[str]) -> list[str]:
        """回收转正后已无引用的候选分数段（保留消费者可能正在读的那一段）。"""
        if os.getenv("QSG_PROMOTE_PURGE", "1") in {"0", "false", "False", ""}:
            return []
        removed: list[str] = []
        prefix = f"qsg_score_candidate_{task_id}_"
        for child in sorted(segment_manager.shm_dir().glob(f"{prefix}*")):
            if child.name in keep:
                continue
            try:
                if segment_manager.delete_segment(child.name, conn=self.conn):
                    removed.append(child.name)
            except segment_manager.SegmentError:
                logger.warning("回收候选分数段失败：%s", child.name)
        return removed

    def stop_role(self, role: str) -> list[str]:
        """停止某角色的全部链路，返回 task_id 列表（用于激活后清理旧正式链）。"""
        with self._lock:
            stopped: list[str] = []
            for key, chain_obj in list(self.chains.items()):
                if key[1] != role:
                    continue
                try:
                    chain_obj.stop()
                except Exception:  # noqa: BLE001
                    logger.exception("停止链路失败：%s", key)
                self.chains.pop(key, None)
                stopped.append(key[0])
            return stopped

    def stop_all(self) -> None:
        with self._lock:
            self._stop_all_locked()

    def _stop_all_locked(self) -> None:
        for chain_obj in list(self.chains.values()):
            try:
                chain_obj.stop()
            except Exception:  # pragma: no cover - 收尾不阻断退出
                logger.exception("停止链路失败")
        self.chains.clear()
