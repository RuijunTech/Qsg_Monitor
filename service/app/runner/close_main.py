"""盘后日终打分编排（issue #58）：``python -m app.runner.close_main [--date D]``。

一次执行的链路：

1. 启动前校验（fail fast，不重试类）：因子目录内存在覆盖 ``FACTOR_NAMES`` 的
   ``.so``；隔离段名不得与实时段（因子/分数）相同；日期必须是当日
   （Q5：``--date`` 仅用于运维手动重跑当日）；
2. 拉起 ``qsg-signal-live`` 收盘截止回放（``--catchup --speed 0 --close-tick-time
   15:00:00 --close-grace-ms 30000``），读到 EOF、只喂 <= 15:00:30 的事件；
3. 读 marker：``saw_close=false``（当日未见收盘 tick）→ 不写表、exit 2（重试类）；
4. 单轮推理（MultiRunner，``pool_trade_date=D`` 固定当日池）→ 分数段
   ``qsg_scores_close`` → :class:`CloseScoreWriter` 按模型整块事务替换写入
   ``model_score_close``；
5. 成功后清理隔离段；状态写 JSON（日志 + 状态文件，无外部推送）。

退出码（watcher 据此分类重试）：

- 0 成功
- 2 数据不完整（saw_close=false / 因子进程 rc≠0 / marker 缺失）——重试类
- 3 推理异常（模型失败/无输出帧）——重试类
- 4 当日池为空——不重试
- 5 配置非法（因子目录/段名/日期）——不重试

环境变量（默认值与实时链路对齐）：

- ``IMMUTABLE_DB``                  不可变状态库（池 + registry）
- ``QSG_CLOSE_FACTOR_DIR``          日终因子目录（默认 /nas/qsg_monitor/runtime/factors-close）
- ``QSG_CLOSE_TICK_TIME``           收盘时刻（默认 15:00:00）
- ``QSG_CLOSE_GRACE_MS``            收盘宽限毫秒（默认 30000）
- ``QSG_CLOSE_MDBX_ROOT``           MDBX 根（默认同 QUOTE_MDBX_ROOT）
- ``QSG_SIGNAL_LIVE_BIN``           因子宿主二进制（同实时链路）
- ``QSG_MODELS_ROOT``               模型根
- ``QSG_CLOSE_CAPACITY``            分数段槽位（默认同实时）
- ``QSG_CLOSE_STATUS_DIR``          状态/marker/锁目录（默认 /nas/qsg_monitor/status）
"""

from __future__ import annotations

import argparse
import fcntl
import json
import logging
import os
import sqlite3
import struct
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional
from zoneinfo import ZoneInfo

from ..persistence.schema import init_immutable_db
from ..scoring import multi_contracts as mc
from ..scoring.close_writer import CloseScoreWriter
from ..scoring.contracts import FACTOR_NAMES
from ..scoring.score_segment_v2 import ScoreReaderV2, create_segment
from .multi import MultiRunner

logger = logging.getLogger("qsg.runner.close_main")

CST = ZoneInfo("Asia/Shanghai")

# 退出码（与 watcher 的重试分类联动：{2,3} 重试，其余不重试）。
RC_OK = 0
RC_INCOMPLETE = 2
RC_SCORING = 3
RC_EMPTY_POOL = 4
RC_CONFIG = 5
RETRYABLE_RCS = frozenset({RC_INCOMPLETE, RC_SCORING})


@dataclass
class FactorPhase:
    """因子阶段结果（spawn_factor 的返回；测试注入替身用）。"""

    rc: int
    marker: Optional[dict[str, Any]] = None


@dataclass
class CloseDeps:
    """run_close 的可注入环境（唯一新接缝：编排边界）。"""

    immutable_db: Path
    factor_dir: Path
    factor_flink: Path
    factor_shm_name: str
    score_segment: Path
    models_root: Path
    status_dir: Path
    close_tick_time: str = "15:00:00"
    close_grace_ms: int = 30_000
    signal_live_bin: str = ""
    mdbx_root: str = ""
    capacity: int = mc.DEFAULT_V2_CAPACITY
    # 由 _validate 扫描因子目录填充；spawn 阶段按此列表传 `--signal`。
    factor_files: tuple[Path, ...] = ()
    # 注入点：因子阶段（默认真实子进程）；时钟（判定"当日"）。
    spawn_factor: Callable[[], FactorPhase] = None  # type: ignore[assignment]
    now: Callable[[], datetime] = lambda: datetime.now(CST)
    # 运行期状态（由 run_close 填充，测试/状态文件可读）。
    date: str = ""
    release_id: str = ""
    log: list[str] = field(default_factory=list)

    # ── 默认装配（环境变量 → deps）────────────────────────────────────────

    @classmethod
    def from_env(cls) -> "CloseDeps":
        shm_dir = Path(os.getenv("QSG_SHM_DIR", "").strip() or "/dev/shm")
        status_dir = Path(os.getenv("QSG_CLOSE_STATUS_DIR", "").strip() or "/nas/qsg_monitor/status")
        deps = cls(
            immutable_db=Path(os.getenv("IMMUTABLE_DB", "/nas/qsg_monitor/state/immutable.db")),
            factor_dir=Path(os.getenv(
                "QSG_CLOSE_FACTOR_DIR", "/nas/qsg_monitor/runtime/factors-close")),
            factor_flink=shm_dir / "qsg_factors_close.flink",
            factor_shm_name="qsg_factors_close",
            score_segment=shm_dir / "qsg_scores_close",
            models_root=Path(os.getenv("QSG_MODELS_ROOT", "").strip() or mc.DEFAULT_MODELS_ROOT),
            status_dir=status_dir,
            close_tick_time=os.getenv("QSG_CLOSE_TICK_TIME", "15:00:00"),
            close_grace_ms=int(os.getenv("QSG_CLOSE_GRACE_MS", "30000")),
            signal_live_bin=os.getenv("QSG_SIGNAL_LIVE_BIN", ""),
            mdbx_root=os.getenv("QSG_CLOSE_MDBX_ROOT", os.getenv("QUOTE_MDBX_ROOT", "/srv/quote/data")),
            capacity=int(os.getenv("QSG_CLOSE_CAPACITY", str(mc.DEFAULT_V2_CAPACITY))),
        )
        deps.spawn_factor = _default_spawn_factor(deps)
        return deps


def _default_spawn_factor(deps: CloseDeps) -> Callable[[], FactorPhase]:
    """默认因子阶段：拉起 qsg-signal-live 收盘截止回放，读回 marker。"""

    def spawn() -> FactorPhase:
        if not deps.factor_files:
            logger.error("close: 因子文件列表为空（未扫描因子目录？）")
            return FactorPhase(rc=-1, marker=None)
        marker_path = deps.status_dir / f"close_{deps.date}_marker.json"
        cmd = [
            deps.signal_live_bin,
            "--db-root", deps.mdbx_root,
            "--date", deps.date,
        ]
        for path in deps.factor_files:
            cmd += ["--signal", str(path)]
        cmd += [
            "--segment", str(deps.factor_flink),
            "--segment-name", deps.factor_shm_name,
            "--catchup", "--speed", "0",
            "--close-tick-time", deps.close_tick_time,
            "--close-grace-ms", str(deps.close_grace_ms),
            "--close-marker", str(marker_path),
        ]
        logger.info("close: 拉起因子回放：%s", " ".join(cmd))
        try:
            proc = subprocess.run(cmd, check=False)
        except OSError as exc:
            logger.error("close: 拉起因子宿主失败：%s", exc)
            return FactorPhase(rc=-1, marker=None)
        marker = _read_marker(marker_path)
        return FactorPhase(rc=proc.returncode, marker=marker)

    return spawn


def _read_marker(path: Path) -> Optional[dict[str, Any]]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _as_uuid(value: str) -> str:
    """分数段 v2 的追踪字段只接受 UUID（或空）；非法值降级为空串并告警。"""
    import uuid as _uuid
    try:
        return str(_uuid.UUID(value))
    except (ValueError, AttributeError, TypeError):
        if value:
            logger.warning("close: 追踪字段不是合法 UUID，降级为空：%r", value)
        return ""


def _task_uuid(date: str) -> str:
    """``close_<D>`` 的确定性 UUID（段内编码用；表里仍存可读名，见 close_writer）。"""
    import uuid as _uuid
    return str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"qsg:close:{date}"))


def _close_excluded_models(deps: CloseDeps) -> set[str]:
    """Q3=a：日终因子段列集 vs 各模型登记的 input_factors，缺列的模型跳过。

    列集 = 裸信号名（``value`` 字段）+ ``signal.field``；未登记 input_factors
    的模型不排除（照常跑，缺列由适配器/模型自行报错——与实时链路同语义）。
    """
    from .factor_snapshot import FactorSnapshot, FactorSnapshotError
    from .multi import load_registry

    try:
        with FactorSnapshot(deps.factor_flink) as snapshot:
            reading = snapshot.read()
    except (FactorSnapshotError, OSError) as exc:
        logger.warning("close: 读日终因子段列集失败（不排除模型）：%s", exc)
        return set()
    columns: set[str] = set()
    for value in reading.values.values():
        signal = value.signal
        columns.add(signal)
        payload = value.payload if isinstance(value.payload, dict) else {}
        fields = payload.get("values")
        if isinstance(fields, dict):
            columns.update(f"{signal}.{k}" for k in fields)
        elif isinstance(fields, list):
            for item in fields:
                if isinstance(item, (list, tuple)) and item:
                    columns.add(f"{signal}.{item[0]}")

    excluded: set[str] = set()
    try:
        conn = sqlite3.connect(f"file:{deps.immutable_db}?mode=ro", uri=True, timeout=30)
        try:
            specs = load_registry(conn, deps.models_root)
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("close: 读 registry 失败（不排除模型）：%s", exc)
        return set()
    for spec in specs:
        if not spec.input_factors:
            continue
        missing = [f for f in spec.input_factors if f not in columns]
        if missing:
            excluded.add(spec.model_id)
            logger.info(
                "close: 模型 %s 需要因子列 %s 不在日终因子段中，本轮跳过",
                spec.model_id, missing,
            )
    return excluded


def _factor_name_from_file(path: Path) -> str:
    """文件名 → 因子名：``libfoo_signal.so`` / ``foo.so`` 都归一为 ``foo``。"""
    stem = path.stem
    if stem.startswith("lib"):
        stem = stem[3:]
    if stem.endswith("_signal"):
        stem = stem[:-7]
    return stem


def _scan_factor_files(factor_dir: Path) -> tuple[Path, ...]:
    """读取目录下全部 ``*.so``（排序保证加载顺序确定）。"""
    try:
        entries = list(factor_dir.iterdir())
    except OSError:
        return ()
    return tuple(
        sorted(
            (p for p in entries if p.is_file() and p.suffix == ".so"),
            key=lambda p: (p.name, str(p)),
        )
    )


def _factor_release_id(files: tuple[Path, ...]) -> str:
    """目录内容派生稳定 release_id（无 manifest 时用于追踪）。"""
    import hashlib
    import uuid as _uuid

    digest = hashlib.sha256()
    for path in files:
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\x00")
        try:
            with path.open("rb") as fh:
                for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                    digest.update(chunk)
        except OSError:
            digest.update(b"<unreadable>")
    return str(_uuid.uuid5(_uuid.NAMESPACE_URL, f"qsg:close-factors:{digest.hexdigest()}"))


def _validate(deps: CloseDeps, date: str) -> Optional[int]:
    """启动前校验；返回退出码（None = 通过）。"""
    if date != deps.now().strftime("%Y%m%d"):
        logger.error("close: --date 只允许当日（%s != 今日），历史回填不支持", date)
        return RC_CONFIG
    files = _scan_factor_files(deps.factor_dir)
    if not files:
        logger.error("close: 因子目录下没有 .so：%s", deps.factor_dir)
        return RC_CONFIG
    inferred = [_factor_name_from_file(p) for p in files]
    duplicates = sorted({name for name in inferred if inferred.count(name) > 1})
    if duplicates:
        logger.error("close: 因子文件名重复映射到同一因子：%s", duplicates)
        return RC_CONFIG
    names = set(inferred)
    missing = sorted(set(FACTOR_NAMES) - names)
    if missing:
        logger.error("close: 因子目录缺少必要 .so（按文件名推断）：%s", missing)
        return RC_CONFIG
    extra = sorted(names - set(FACTOR_NAMES))
    if extra:
        logger.warning("close: 因子目录含未在 FACTOR_NAMES 中的 .so，将一并加载：%s", extra)
    deps.factor_files = files
    deps.release_id = _factor_release_id(files)
    if not deps.signal_live_bin or not os.access(deps.signal_live_bin, os.X_OK):
        logger.error("close: 因子宿主不可执行：%r", deps.signal_live_bin)
        return RC_CONFIG
    # 隔离守卫：段名不得与实时链路相同。
    shm_dir = deps.factor_flink.parent
    live_factor = os.getenv("QSG_FACTOR_SEGMENT", "qsg_factors")
    live_factor = Path(live_factor) if Path(live_factor).is_absolute() else shm_dir / live_factor
    live_scores = os.getenv("QSG_SCORES_V2", "qsg_scores_v2")
    live_scores = Path(live_scores) if Path(live_scores).is_absolute() else shm_dir / live_scores
    if deps.factor_flink == live_factor or deps.score_segment == live_scores:
        logger.error(
            "close: 隔离段名与实时段冲突（factor=%s score=%s）",
            deps.factor_flink, deps.score_segment,
        )
        return RC_CONFIG
    return None


def _unlink_factor_segment(path: Path) -> None:
    """删因子段：直接是段文件（magic 头）就删它；是 flink 就先删它指向的 shm 再删 flink。"""
    from .factor_snapshot import FACTOR_MAGIC

    head = b""
    try:
        with path.open("rb") as fh:
            head = fh.read(4)
    except OSError:
        pass
    if head == struct.pack("<I", FACTOR_MAGIC):
        path.unlink(missing_ok=True)
        return
    try:
        name = path.read_text(encoding="utf-8").strip().lstrip("/")
        if name:
            (path.parent / name).unlink(missing_ok=True)
    except (OSError, UnicodeDecodeError, ValueError):
        pass
    path.unlink(missing_ok=True)


def _write_status(deps: CloseDeps, payload: dict[str, Any]) -> None:
    payload = {"updated_at": datetime.now(CST).isoformat(timespec="seconds"), **payload}
    try:
        deps.status_dir.mkdir(parents=True, exist_ok=True)
        path = deps.status_dir / f"close_{deps.date}.json"
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
    except OSError as exc:
        logger.warning("close: 写状态文件失败：%s", exc)


@contextmanager
def _flock(lock_path: Path):
    """非阻塞文件锁：并发实例（watcher 重启重触发）互斥，不排队。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            logger.warning("close: 已有实例在跑（%s），本次跳过", lock_path)
            yield False
            return
        yield True
    finally:
        os.close(fd)


def run_close(date: str, deps: CloseDeps) -> int:
    """一次日终执行；返回退出码。异常不外抛（状态文件 + 退出码承载结果）。"""
    deps.date = date
    started = time.monotonic()
    deps.log.clear()

    rc = _validate(deps, date)
    if rc is not None:
        _write_status(deps, {"date": date, "rc": rc, "stage": "validate"})
        return rc
    if deps.spawn_factor is None:
        logger.error("close: spawn_factor 未装配（配置错误）")
        _write_status(deps, {"date": date, "rc": RC_CONFIG, "stage": "validate"})
        return RC_CONFIG

    lock = deps.status_dir / "close.lock"
    with _flock(lock) as owned:
        if not owned:
            return RC_OK  # 并发保护：另一实例正在跑，不算失败

        # 状态/marker 目录就绪（Rust 端写 marker 不会建目录）。
        deps.status_dir.mkdir(parents=True, exist_ok=True)
        # 清残留段（上一次崩溃/失败遗留；回放与建段都会重建）。
        _unlink_factor_segment(deps.factor_flink)
        deps.score_segment.unlink(missing_ok=True)

        # ── 阶段 1：因子回放 ────────────────────────────────────────────
        phase = deps.spawn_factor()
        marker = phase.marker or {}
        saw_close = bool(marker.get("saw_close"))
        if phase.rc != 0:
            logger.error("close: 因子回放失败 rc=%s，不写表", phase.rc)
            _write_status(deps, {"date": date, "rc": RC_INCOMPLETE, "stage": "factor",
                                 "factor_rc": phase.rc, "marker": marker})
            return RC_INCOMPLETE
        if not saw_close:
            logger.error("close: 当日未见收盘 tick（saw_close=false），不写表")
            _write_status(deps, {"date": date, "rc": RC_INCOMPLETE, "stage": "factor",
                                 "factor_rc": 0, "marker": marker})
            return RC_INCOMPLETE

        # ── 阶段 1.2：盘中快照表 → 首次事件日志（收盘定行）──────────────
        # 盘中不再逐 tick 写这张表：收盘时从两张盘中快照表按 seal_prob 阈值建
        # ``first_touch`` 行（price/pct_chg 取快照最新值 = 收盘口径，tick_time 取
        # 首次入池时刻）；249 参数与收盘分由下面阶段 1.5 统一覆盖。
        # 异常只告警，不影响阶段 1.5 与阶段 2 的退出码。
        try:
            from ..audit.snapshot_import import (
                default_min_seal_prob,
                import_limit_up_log_from_snapshots,
            )

            init_immutable_db(deps.immutable_db)  # 表可能还没建（幂等）
            imported = import_limit_up_log_from_snapshots(
                db_path=deps.immutable_db,
                trade_date=date,
                min_seal_prob=default_min_seal_prob(),
            )
            deps.log.append(f"limit_up_first_log 快照导入: {imported}")
            logger.info("close: limit_up_first_log 快照导入 %s", imported)
        except Exception:  # noqa: BLE001 - 导入失败不阻断日终打分
            logger.warning("close: limit_up_first_log 快照导入失败（继续）", exc_info=True)

        # ── 阶段 1.5：首次事件日志 → 收盘口径填充 ─────────────────────
        # 只有 ``saw_close`` 成立才写（数据证据，不看墙钟）。只 UPDATE 不改行，
        # 所以 backend 的事件写入先落库即可；异常只告警，不影响阶段 2 与退出码。
        try:
            from ..audit.close_fill import fill_limit_up_log_from_snapshot

            init_immutable_db(deps.immutable_db)  # 表可能还没建（幂等）
            stats = fill_limit_up_log_from_snapshot(
                db_path=deps.immutable_db,
                trade_date=date,
                segment=deps.factor_flink,
                model_dir=deps.models_root / "limit_up_v3" / "v1" / "model",
            )
            deps.log.append(f"limit_up_first_log 收盘填充: {stats}")
            logger.info("close: limit_up_first_log 收盘填充 %s", stats)
        except Exception:  # noqa: BLE001 - 填充失败不阻断日终打分
            logger.warning("close: limit_up_first_log 收盘填充失败（继续）", exc_info=True)

        # ── 阶段 2：单轮推理 ────────────────────────────────────────────
        # Q3=a：日终因子段缺列的模型（如引用非 8 因子列的 qlib 模型）跳过。
        excluded_models = _close_excluded_models(deps)
        try:
            init_immutable_db(deps.immutable_db)
            create_segment(deps.score_segment, capacity=deps.capacity)
            runner = MultiRunner(
                immutable_db=deps.immutable_db,
                factor_source=deps.factor_flink,
                score_segment=deps.score_segment,
                models_root=deps.models_root,
                release_id=_as_uuid(deps.release_id),
                task_id=_task_uuid(date),
                registry_refresh_s=0.0,
                status_path=deps.status_dir / f"close_{date}_runner.json",
                pool_trade_date=date,
                exclude_models=excluded_models,
            )
            report = runner.run_round()
            runner.close()
            with ScoreReaderV2(deps.score_segment) as reader:
                frames = reader.snapshot()
        except Exception as exc:  # noqa: BLE001 - 编排层兜底
            logger.exception("close: 推理阶段异常：%s", exc)
            _write_status(deps, {"date": date, "rc": RC_SCORING, "stage": "scoring",
                                 "error": f"{type(exc).__name__}: {exc}", "marker": marker})
            return RC_SCORING

        if report.pool_size == 0:
            logger.error("close: 当日池为空（live 未跑或未写到收盘），不写表")
            _write_status(deps, {"date": date, "rc": RC_EMPTY_POOL, "stage": "scoring",
                                 "marker": marker, "report": _report_dict(report)})
            return RC_EMPTY_POOL

        # ── 阶段 3：落表（按模型整块替换）───────────────────────────────
        try:
            written = CloseScoreWriter(deps.immutable_db).replace_frames(
                frames, task_id_override=f"close_{date}")
        except Exception as exc:  # noqa: BLE001
            logger.exception("close: 落表异常：%s", exc)
            _write_status(deps, {"date": date, "rc": RC_SCORING, "stage": "write",
                                 "error": f"{type(exc).__name__}: {exc}", "marker": marker})
            return RC_SCORING

        failed = [e for e in report.errors]
        rc = RC_SCORING if (report.models_failed or not frames) else RC_OK
        if rc == RC_OK:
            _unlink_factor_segment(deps.factor_flink)
            deps.score_segment.unlink(missing_ok=True)
        _write_status(deps, {
            "date": date, "rc": rc, "stage": "done",
            "release_id": deps.release_id, "task_id": f"close_{date}",
            "pool_size": report.pool_size, "input_rows": report.input_rows,
            "excluded_models": sorted(excluded_models),
            "models_ok": report.models_ok, "models_failed": report.models_failed,
            "frames": len(frames), "written": written, "errors": failed,
            "elapsed_s": round(time.monotonic() - started, 1), "marker": marker,
        })
        logger.info(
            "close: 完成 rc=%s pool=%d rows=%d frames=%d models_ok=%d models_failed=%d",
            rc, report.pool_size, sum(written.values()), len(frames),
            report.models_ok, report.models_failed,
        )
        return rc


def _report_dict(report: Any) -> dict[str, Any]:
    from dataclasses import asdict
    return asdict(report)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    parser = argparse.ArgumentParser(description="盘后日终打分（issue #58）")
    parser.add_argument("--date", default=None, help="交易日 YYYYMMDD（仅允许当日）")
    args = parser.parse_args(argv)
    deps = CloseDeps.from_env()
    date = args.date or deps.now().strftime("%Y%m%d")
    return run_close(date, deps)


if __name__ == "__main__":
    raise SystemExit(main())
