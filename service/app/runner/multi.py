"""multi-model Runner（策略计算任务的新执行形态，§4）。

每轮（上一轮完成后 +5s，D6）：

1. （到期时）刷新 registry：新模型加载、停用停跑、版本变更拒绝（D16/D24）；
2. 只读 immutable.db 取池（看板快照表全量行并集，D8）；
3. 读因子段稳定快照（沿用 ``FactorSnapshot``），组装输入行 = **池 ∩ 因子覆盖集**
   （D23：无因子标的不出分、不喂全零行）；
4. 线程池并行推理（``min(模型数, 8)``，软超时按模型，失败/超时互不阻断，D7/D25）；
5. 每模型多输出同帧写分数段 v2（D14）；
6. 写状态文件（供 FastAPI 状态接口/告警读取，D27）。

同轮所有模型用同一份因子快照 + 同一份池（快照一致性，D10）。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from ..scoring import multi_contracts as mc
from ..scoring.score_segment_v2 import ScoreWriterV2, SegmentV2Error
from .factor_snapshot import FactorSnapshot, FactorSnapshotError
from .pipeline import _group_by_symbol

logger = logging.getLogger("qsg.runner.multi")


# ── registry / 池（immutable.db 只读，WAL 多读单写并发安全）──────────────────


@dataclass(frozen=True)
class ModelSpec:
    """registry 一行的已校验形态。"""

    model_id: str
    model_version: str
    enabled: bool
    display_name: str
    admission_output: Optional[str]
    expanded_path: Path
    entry: str
    input_factors: tuple[str, ...]  # 空 = 全部因子
    timeout_s: float


def _ro_connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def load_registry(conn: sqlite3.Connection, models_root: Path) -> list[ModelSpec]:
    rows = conn.execute(
        "SELECT model_id, model_version, enabled, display_name, admission_output, "
        " expanded_path, entry, input_factors, timeout_s FROM model_registry "
        "WHERE enabled = 1"
    ).fetchall()
    specs: list[ModelSpec] = []
    for (model_id, version, enabled, display, admission, expanded, entry,
         input_factors, timeout_s) in rows:
        try:
            mc.check_name(str(model_id), what="model_id")
        except mc.ContractViolation as exc:
            logger.error("multi: registry 行非法，跳过：%s", exc)
            continue
        try:
            factors = json.loads(input_factors) if input_factors else []
        except (TypeError, ValueError):
            factors = []
        expanded_path = Path(expanded)
        if not expanded_path.is_absolute():
            expanded_path = models_root / expanded_path
        specs.append(
            ModelSpec(
                model_id=str(model_id),
                model_version=str(version),
                enabled=bool(enabled),
                display_name=str(display or model_id),
                admission_output=str(admission) if admission else None,
                expanded_path=expanded_path,
                entry=str(entry),
                input_factors=tuple(str(n) for n in factors if isinstance(n, str)),
                timeout_s=float(timeout_s) if timeout_s else mc.DEFAULT_MODEL_TIMEOUT_S,
            )
        )
    return specs


def load_admission_output(conn: sqlite3.Connection, *, enabled_only: bool = True) -> Optional[str]:
    """准入门槛字段（D19）；``enabled_only=False`` 供停用守护（D24）用：
    被停用的 admission 行也要能看到，否则护盾查不到来源。"""
    where = (
        "admission_output IS NOT NULL AND admission_output != '' AND enabled = 1"
        if enabled_only
        else "admission_output IS NOT NULL AND admission_output != ''"
    )
    row = conn.execute(
        f"SELECT admission_output FROM model_registry WHERE {where} LIMIT 1"
    ).fetchone()
    return str(row[0]) if row else None


def _trade_date_hint() -> str | None:
    """signal_ingest 写入的当前交易日（live/replay）。无/非法返回 None。

    竞价开始前/开盘初期，池表可能还没有任何当日行；若 Runner 仍取池表
    ``MAX(trade_date)`` 会回落到昨日，导致当日入池后分数仍写到昨日。
    """
    path = Path(os.getenv("QSG_TRADE_DATE_FILE", "/dev/shm/qsg_trade_date"))
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value if len(value) == 8 and value.isdigit() else None


def load_pool(conn: sqlite3.Connection) -> tuple[str, set[str]]:
    """看板快照表当日行并集（展示过滤前，D8）；返回 ``(trade_date, codes)``。

    trade_date 取池表内最大日期（与看板 ``panels_trade_date`` 同一"池即当日"语义）；
    标的只取**该最大日期**的行——历史日期上过板、今日不在池的票不得混入
    （截面 rank 的输入宇宙必须是当日池，见 issue #58）。
    """
    codes_by_date: dict[str, set[str]] = {}
    for table in mc.BOARD_POOL_TABLES:
        try:
            rows = conn.execute(
                f"SELECT DISTINCT trade_date, ts_code FROM {table}"
            ).fetchall()
        except sqlite3.Error as exc:
            logger.warning("multi: 读池表 %s 失败：%s", table, exc)
            continue
        for trade_date, ts_code in rows:
            if trade_date and ts_code:
                codes_by_date.setdefault(str(trade_date), set()).add(str(ts_code))
    if not codes_by_date:
        return time.strftime("%Y%m%d"), set()
    trade_date = max(codes_by_date)
    return trade_date, codes_by_date[trade_date]


def admit_candidates(segment: str | None = None) -> set[str]:
    """距涨停价 <= `ADMIT_LIMIT_DISTANCE`（默认 3%）的票（池外候选）。

    用途：盘中表有「分数驱动」入池通道（距涨停价 ≤3% 且 seal_prob ≥0.8），
    而 Runner 原本只给「池 ∩ 因子段」打分 → 池外票永远没有 seal_prob。
    这里把「接近涨停」的全市场票加进喂模型的输入集，分数由下游入池逻辑消费。

    读 shm 快照（与 board 同一份）；段不可用 → 返回空集（不影响原有行为）。
    """
    from ..board._snapshot_common import ADMIT_LIMIT_DISTANCE, within_limit_distance
    from ..persistence.snapshot_reader import MarketSnapshotReader

    path = (segment or os.getenv(
        "MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_aggregation_snapshot")).strip()
    reader = MarketSnapshotReader(path)
    if not reader.open():
        return set()
    try:
        snapshots = reader.read_snapshots()
    except Exception as exc:  # noqa: BLE001 - 段损坏不阻断打分
        logger.warning("multi: 读行情快照失败（候选集跳过）：%s", exc)
        return set()
    finally:
        reader.close()
    out: set[str] = set()
    for code, snap in snapshots.items():
        if not code.endswith((".SH", ".SZ", ".BJ")):
            continue
        if within_limit_distance(
            snap.get("price"), snap.get("upper_limit"), ADMIT_LIMIT_DISTANCE
        ):
            out.add(code)
    return out


def load_pool_for_date(conn: sqlite3.Connection, trade_date: str) -> set[str]:
    """看板快照表**指定交易日**行并集（盘后日终打分用，issue #58）。

    与 :func:`load_pool` 的当日语义一致，但日期由调用方固定（回放当日重算），
    不取 max——避免跨零点重跑时被池表里更新日期的行干扰。
    """
    codes: set[str] = set()
    for table in mc.BOARD_POOL_TABLES:
        try:
            rows = conn.execute(
                f"SELECT DISTINCT ts_code FROM {table} WHERE trade_date = ?",
                (trade_date,),
            ).fetchall()
        except sqlite3.Error as exc:
            logger.warning("multi: 读池表 %s 失败：%s", table, exc)
            continue
        for (ts_code,) in rows:
            if ts_code:
                codes.add(str(ts_code))
    return codes


# ── 模型适配 ─────────────────────────────────────────────────────────────────


class ModelError(RuntimeError):
    """模型加载/推理失败。"""


class ModelAdapter:
    """把 registry 行包装成可调用模型：``predict(rows, trade_date) -> {code: outputs}``。

    两种形态：
    - **新式**：入口工厂返回的对象带 ``predict(rows, trade_date)``，返回
      ``[{ts_code, <output>: value, ...}, ...]``（全池行进、全池结果出，D9/D10）；
    - **legacy**（``limit_up_v1`` 等 ``.pyz`` 模型）：复用 ``ModelRuntime``（score/
      seal_prob 两列），按 ``LEGACY_OUTPUTS`` 映射成命名字段。
    """

    #: legacy .pyz 模型的输出映射（模型产物列名 → 命名输出）。
    LEGACY_OUTPUTS: dict[str, dict[str, str]] = {
        "limit_up_v1": {
            "next_open_to_limit_rank": "score",
            "prob_limit_close": "seal_prob",
        }
    }

    def __init__(self, spec: ModelSpec) -> None:
        self.spec = spec
        self._predict: Optional[Callable[[list[dict], int], list[dict]]] = None
        self._legacy: Any = None

    def load(self) -> None:
        if self._predict is not None:
            return
        # legacy 判定：解压后的 .pyz 目录带 __main__.py；新式模型是普通包/模块。
        legacy_map = (
            self.LEGACY_OUTPUTS.get(self.spec.model_id)
            if (self.spec.expanded_path / "__main__.py").is_file()
            else None
        )
        if legacy_map is not None:
            from .model_runtime import ModelRuntime, ModelRuntimeError

            module, _, attr = self.spec.entry.partition(":")
            runtime = ModelRuntime(
                self.spec.expanded_path,
                entry=f"{module}:{attr}" if attr else None,
                model_path="model",
            )
            try:
                runtime.load()
            except ModelRuntimeError as exc:
                raise ModelError(f"加载 {self.spec.model_id} 失败：{exc}") from exc
            self._legacy = (runtime, legacy_map)
            self._predict = self._legacy_predict
            return
        # 新式：import 入口工厂 → factory(model_path) → predict(rows, trade_date)
        import importlib
        import sys

        module_name, _, attr = self.spec.entry.partition(":")
        path = str(self.spec.expanded_path)
        if path in sys.path:
            sys.path.remove(path)
        sys.path.insert(0, path)
        # 同名模块可能来自其它 expanded 目录（测试/多版本）：清掉缓存再导入。
        for key in list(sys.modules):
            if key != module_name and not key.startswith(module_name + "."):
                continue
            cached = sys.modules.get(key)
            origin = getattr(cached, "__file__", "") or ""
            if not origin.startswith(path):
                del sys.modules[key]
        try:
            module = importlib.import_module(module_name)
            factory = getattr(module, attr, None)
            if factory is None or not callable(factory):
                raise ModelError(f"{self.spec.entry} 缺少可调用入口")
            model = factory(str(self.spec.expanded_path / "model"))
        except Exception as exc:  # noqa: BLE001
            raise ModelError(f"加载 {self.spec.model_id} 失败：{exc}") from exc
        predict = getattr(model, "predict", None)
        if predict is None or not callable(predict):
            raise ModelError(f"{self.spec.model_id} 缺少 predict(rows, trade_date)")
        self._legacy = None
        self._predict = predict

    def _legacy_predict(self, rows: list[dict], trade_date: int) -> list[dict]:
        runtime, mapping = self._legacy
        result = runtime.score(rows)
        out: list[dict] = []
        for row in result.rows:
            item: dict[str, Any] = {"ts_code": row.ts_code}
            item[mapping.get("next_open_to_limit_rank", "score")] = row.score
            item[mapping.get("prob_limit_close", "seal_prob")] = row.seal_prob
            out.append(item)
        return out

    def predict(self, rows: list[dict], trade_date: int) -> dict[str, tuple[tuple[str, float], ...]]:
        """返回 {ts_code: outputs}；输出超上限/命名非法整体抛错（该模型当轮作废）。"""
        assert self._predict is not None
        results = self._predict(rows, trade_date)
        out: dict[str, tuple[tuple[str, float], ...]] = {}
        for item in results:
            code = str(item.get("ts_code") or "")
            if not code:
                continue
            outputs = mc.ModelOutputs.from_mapping(item)
            if not outputs.outputs:
                continue
            out[code] = outputs.outputs
        return out


# ── 运行时 ───────────────────────────────────────────────────────────────────


@dataclass
class ModelStat:
    ok_rounds: int = 0
    failed_rounds: int = 0
    timeout_rounds: int = 0
    last_rows: int = 0
    last_error: Optional[str] = None
    last_success: Optional[float] = None
    last_round_ms: Optional[float] = None

    def as_dict(self) -> dict:
        return {
            "ok_rounds": self.ok_rounds,
            "failed_rounds": self.failed_rounds,
            "timeout_rounds": self.timeout_rounds,
            "last_rows": self.last_rows,
            "last_error": self.last_error,
            "last_success": self.last_success,
            "last_round_ms": self.last_round_ms,
        }


@dataclass
class RoundReport:
    trade_date: str = ""
    pool_size: int = 0
    input_rows: int = 0
    models_ok: int = 0
    models_failed: int = 0
    frames_written: int = 0
    errors: list[str] = field(default_factory=list)


class MultiRunner:
    """单实例编排器；测试直接调 :meth:`run_round`，进程入口循环调用。"""

    def __init__(
        self,
        *,
        immutable_db: str | Path,
        factor_source: str | Path,
        score_segment: str | Path,
        models_root: str | Path | None = None,
        release_id: str = "",
        task_id: str = "",
        round_interval: float = mc.ROUND_INTERVAL_S,
        registry_refresh_s: float = mc.REGISTRY_REFRESH_S,
        empty_alarm_rounds: int = mc.DEFAULT_EMPTY_ALARM_ROUNDS,
        status_path: str | Path | None = None,
        clock: Callable[[], float] = time.monotonic,
        now_s: Callable[[], float] = time.time,
        pool_trade_date: str | None = None,
        exclude_models: Optional[set[str]] = None,
        factor_sources: Optional[dict[str, str | Path]] = None,
    ) -> None:
        self.immutable_db = Path(immutable_db)
        self.factor_source = Path(factor_source)
        # 按模型指定独立因子段（如 live_clf → qsg_factors_live）；
        # 未列出的模型沿用默认 factor_source。
        self.factor_sources: dict[str, Path] = {
            str(model_id): Path(source)
            for model_id, source in (factor_sources or {}).items()
        }
        self.score_segment = Path(score_segment)
        self.models_root = Path(models_root or mc.DEFAULT_MODELS_ROOT)
        self.release_id = release_id
        self.task_id = task_id
        self.round_interval = round_interval
        self.registry_refresh_s = registry_refresh_s
        self.empty_alarm_rounds = empty_alarm_rounds
        self.status_path = (
            Path(status_path) if status_path is not None
            else self.score_segment.with_suffix(".status.json")
        )
        self._clock = clock
        self._now_s = now_s
        # 固定打分交易日（盘后日终链路用）：非空时取池不再取 max，直接用该日期。
        self.pool_trade_date = pool_trade_date
        # 排除模型（盘后日终链路用，Q3=a）：因子列在本次因子段中不可覆盖的模型
        # 直接不参与（日志一行，不算失败不告警）。key=model_id。
        self.exclude_models = set(exclude_models) if exclude_models else set()
        self._exclude_logged: set[str] = set()
        # spec → adapter/stat；registry 刷新按 model_id 增量合并（版本/启停语义见下）。
        self._adapters: dict[str, ModelAdapter] = {}
        self._specs: dict[str, ModelSpec] = {}
        self._stats: dict[str, ModelStat] = {}
        self._versions: dict[str, str] = {}
        self._inflight: set[str] = set()
        self._executor: Optional[ThreadPoolExecutor] = None
        self._writer: Optional[ScoreWriterV2] = None
        self._last_registry_refresh = float("-inf")
        self._rounds = 0
        self._rounds_without_output = 0
        self._empty_pool_rounds = 0
        self._last_round_at: Optional[float] = None
        # 打分审计（默认关闭；回放排障用）：每轮把「涨停打分」「入池」写 JSONL。
        self._audit = None
        self._audit_disabled = False
        self._audit_pending_round: Optional[tuple[dict, dict, dict]] = None
        self._lock = threading.Lock()

    # ── 状态 ─────────────────────────────────────────────────────────────

    def status(self) -> dict:
        with self._lock:
            return {
                "updated_at": self._last_round_at,
                "rounds": self._rounds,
                "rounds_without_output": self._rounds_without_output,
                "empty_pool_rounds": self._empty_pool_rounds,
                "models": {
                    model_id: {
                        "version": self._versions.get(model_id),
                        **self._stats[model_id].as_dict(),
                    }
                    for model_id in sorted(self._specs)
                },
            }

    def _write_status(self, report: RoundReport) -> None:
        from dataclasses import asdict

        payload = {**self.status(), "last_round": asdict(report)}
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.status_path.parent, suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            os.replace(tmp, self.status_path)
        except OSError as exc:
            logger.warning("multi: 写状态文件失败：%s", exc)

    # ── registry 刷新 ────────────────────────────────────────────────────

    def refresh_registry(self) -> None:
        """启动读 + 周期重读；变更下一轮生效（本方法在轮首调用即满足）。"""
        conn = None
        try:
            conn = _ro_connect(self.immutable_db)
            specs = {spec.model_id: spec for spec in load_registry(conn, self.models_root)}
            admission = load_admission_output(conn, enabled_only=False)
        except sqlite3.Error as exc:
            logger.error("multi: 读 registry 失败（沿用上一轮）：%s", exc)
            return
        finally:
            if conn is not None:
                conn.close()

        admission_model = admission.split(".", 1)[0] if admission else None
        with self._lock:
            # 日终链路排除（Q3=a）：因子覆盖不足的模型跳过（一次日志，不入 specs）。
            for model_id in self.exclude_models:
                if model_id in specs and model_id not in self._exclude_logged:
                    self._exclude_logged.add(model_id)
                    logger.info(
                        "multi: 模型 %s 因子列在本因子段不可覆盖，本轮跳过（日终链路）",
                        model_id,
                    )
            for model_id in self.exclude_models:
                specs.pop(model_id, None)
            # 停用（D24）：准入主模型拒绝停用，其余下一轮停跑。
            for model_id in list(self._specs):
                if model_id in specs:
                    continue
                if model_id == admission_model:
                    logger.error(
                        "multi: 拒绝停用准入主模型 %s（admission_output=%s）；"
                        "如需停用请先把 admission_output 指向别处", model_id, admission)
                    continue
                self._specs.pop(model_id)
                self._adapters.pop(model_id, None)
            for model_id, spec in specs.items():
                old = self._specs.get(model_id)
                if old is not None and old.model_version != spec.model_version:
                    # 盘中版本变更拒绝生效（D16）。
                    logger.error(
                        "multi: 模型 %s 版本盘中变更 %s → %s，拒绝生效（需重启）",
                        model_id, old.model_version, spec.model_version)
                    continue
                if model_id not in self._specs:
                    self._specs[model_id] = spec
                    self._stats.setdefault(model_id, ModelStat())
                    self._versions[model_id] = spec.model_version

    def _ensure_adapters(self) -> list[tuple[ModelSpec, ModelAdapter]]:
        out = []
        for model_id, spec in list(self._specs.items()):
            adapter = self._adapters.get(model_id)
            if adapter is None:
                adapter = ModelAdapter(spec)
                try:
                    adapter.load()
                except ModelError as exc:
                    logger.error("multi: %s", exc)
                    self._stats[model_id].failed_rounds += 1
                    self._stats[model_id].last_error = str(exc)
                    continue  # 单模型加载失败只降级该模型（§7）
                self._adapters[model_id] = adapter
            out.append((spec, adapter))
        return out

    def _executor_pool(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=mc.MAX_MODEL_THREADS,
                thread_name_prefix="qsg-model",
            )
        return self._executor

    def _writer_open(self) -> ScoreWriterV2:
        if self._writer is None:
            self._writer = ScoreWriterV2(
                self.score_segment, release_id=self.release_id, task_id=self.task_id
            )
        return self._writer

    # ── 一轮 ─────────────────────────────────────────────────────────────

    def run_round(self) -> RoundReport:
        """执行一轮：池 → 快照 → 并行推理 → 写段。异常不外抛（轮内自愈）。"""
        self._rounds += 1
        report = RoundReport()
        self._audit_pending_round = None
        now = self._clock()
        if now - self._last_registry_refresh >= self.registry_refresh_s:
            self.refresh_registry()
            self._last_registry_refresh = now

        # 池 + registry 同轮一致（D10）。日终链路（pool_trade_date 固定）只取该日池。
        conn = None
        try:
            conn = _ro_connect(self.immutable_db)
            if self.pool_trade_date is not None:
                trade_date = self.pool_trade_date
                pool = load_pool_for_date(conn, trade_date)
            elif (hint := _trade_date_hint()) is not None:
                # 以 signal_ingest 的当前交易日为准（replay 日是回放日）。
                # 池可能为空（尚未入池）；本轮无输入行则空转，入池后再出分。
                trade_date = hint
                pool = load_pool_for_date(conn, trade_date)
            else:
                trade_date, pool = load_pool(conn)
        except sqlite3.Error as exc:
            report.errors.append(f"读池失败：{exc}")
            logger.error("multi: 读 immutable.db 失败：%s", exc)
            self._finish_round(report)
            return report
        finally:
            if conn is not None:
                conn.close()
        report.trade_date = trade_date
        report.pool_size = len(pool)

        audit = self._ensure_audit(trade_date)
        if audit is not None:
            # 快照只读一次，涨停检测与入池判据共用（失败返回空 dict，不影响打分）。
            self._audit_pending_round = (audit.read_snapshots(), {}, {})

        # 「分数驱动」入池的前置：池外「接近涨停」的票也要出分（否则查不到 seal_prob）。
        # 只扩大喂模型的输入集，池表本身仍由盘中表写入逻辑决定。
        try:
            candidates = admit_candidates()
        except Exception as exc:  # noqa: BLE001 - 候选集失败不影响原有池内打分
            logger.debug("multi: 候选集读取失败（忽略）：%s", exc)
            candidates = set()
        if candidates:
            extra = candidates - pool
            if extra:
                logger.debug("multi: 候选集 +%d 只（接近涨停、池外）", len(extra))
            pool = pool | candidates

        # 因子快照（一次读取、签名校验；不稳定重试由 FactorSnapshot 内部处理）。
        # 必须用上下文管理器：Snapshot 持有 mmap/fd，逐轮不关会持续泄漏。
        try:
            with FactorSnapshot(self.factor_source) as snapshot:
                reading = snapshot.read()
        except FactorSnapshotError as exc:
            report.errors.append(f"因子段不可用：{exc}")
            logger.error("multi: 因子段不可用：%s", exc)
            self._finish_round(report)
            return report
        grouped = _group_by_symbol(reading)
        # 独立因子段：按模型各取一次快照（同一轮内），未配置的模型沿用默认 grouped。
        grouped_by_model: dict[str, dict] = {}
        for model_id, source in self.factor_sources.items():
            try:
                with FactorSnapshot(source) as extra:
                    grouped_by_model[model_id] = _group_by_symbol(extra.read())
            except FactorSnapshotError as exc:
                # 单模型降级：本轮跳过该模型，不影响其它模型。
                logger.warning(
                    "multi: 模型 %s 的因子段不可用（本轮跳过）：%s", model_id, exc
                )
                report.errors.append(f"{model_id}: 因子段不可用")
        # 输入行 = 池 ∩ 因子覆盖集（D23）：只有当日快照表里的标的才打分。
        # 池内无因子的标的不出分、不喂全零行；池外标的一律不参与推理。
        rows = [grouped[code] for code in sorted(pool) if code in grouped]
        report.input_rows = len(rows)

        pairs = self._ensure_adapters()
        if not pairs:
            report.errors.append("无可运行模型")
        # 每个模型的输入行（独立段的模型用自己的覆盖集，其余用默认 rows）。
        rows_by_model: dict[str, list[dict]] = {}
        for spec in self._specs.values():
            own = grouped_by_model.get(spec.model_id)
            rows_by_model[spec.model_id] = (
                rows if own is None else [own[code] for code in sorted(pool) if code in own]
            )

        if not any(rows_by_model.values()):
            self._empty_pool_rounds += 1
            logger.debug("multi: 无输入行（池为空或池内标的无因子覆盖），本轮空转")
            self._finish_round(report)
            return report
        trade_date_int = int(trade_date)
        writer = None
        try:
            writer = self._writer_open()
        except SegmentV2Error as exc:
            report.errors.append(f"分数段不可用：{exc}")
            logger.error("multi: %s", exc)
            self._finish_round(report)
            return report

        executor = self._executor_pool()
        futures: list[tuple[ModelSpec, Future]] = []
        for spec, adapter in pairs:
            if spec.model_id in self._inflight:
                logger.warning("multi: 模型 %s 上一轮仍在执行，本轮跳过", spec.model_id)
                continue
            self._inflight.add(spec.model_id)
            model_rows = rows_by_model.get(spec.model_id) or []
            if not model_rows:
                self._inflight.discard(spec.model_id)
                logger.debug("multi: 模型 %s 本轮无输入行（因子覆盖为空），跳过", spec.model_id)
                continue
            future = executor.submit(adapter.predict, model_rows, trade_date_int)
            # 超时后仍保持 inflight（线程未结束），但必须在真正结束时释放；
            # 否则一次软超时会让该模型永久跳过（历史上连续 600+ 轮空转）。
            future.add_done_callback(
                lambda _f, mid=spec.model_id: self._inflight.discard(mid)
            )
            futures.append((spec, future))

        produced_base = int(self._now_s() * 1000)
        for spec, future in futures:
            stat = self._stats[spec.model_id]
            started = self._clock()
            try:
                outputs_by_code = future.result(timeout=spec.timeout_s)
                model_rows = rows_by_model.get(spec.model_id) or []
                # input_ts = 该股因子行的 ts_event（市场 epoch ns → epoch ms），
                # 不是墙钟。看板用它判断“这个分数对应哪一刻行情”，快回放时
                # 丢弃超前于 board 当前 tick 的分数（见 board.sources.score_is_ahead）。
                ts_by_code: dict[str, int] = {}
                for row in model_rows:
                    if not isinstance(row, dict):
                        continue
                    code = str(row.get("ts_code") or "")
                    try:
                        ts_ns = int(row.get("ts_event") or 0)
                    except (TypeError, ValueError):
                        ts_ns = 0
                    if code and ts_ns > 0:
                        ts_by_code[code] = ts_ns // 1_000_000
                if audit is not None and spec.model_id == audit.model_id:
                    rows_by_code = {
                        str(row.get("ts_code") or ""): row
                        for row in model_rows
                        if isinstance(row, dict) and row.get("ts_code")
                    }
                    scores_by_code: dict[str, float] = {}
                    for code, outputs in outputs_by_code.items():
                        for name, value in outputs:
                            if name == audit.output_name:
                                try:
                                    scores_by_code[str(code)] = float(value)
                                except (TypeError, ValueError):
                                    pass
                                break
                    if self._audit_pending_round is not None:
                        snapshots = self._audit_pending_round[0]
                        self._audit_pending_round = (snapshots, rows_by_code, scores_by_code)
                frames = 0
                for ts_code, outputs in outputs_by_code.items():
                    writer.append(
                        trade_date=trade_date_int, ts_code=ts_code,
                        model_id=spec.model_id, model_version=spec.model_version,
                        outputs=outputs, input_ts=ts_by_code.get(str(ts_code), 0),
                        produced_at=produced_base,
                    )
                    frames += 1
                stat.ok_rounds += 1
                stat.last_rows = frames
                stat.last_success = self._now_s()
                stat.last_round_ms = (self._clock() - started) * 1000
                stat.last_error = None
                report.models_ok += 1
                report.frames_written += frames
            except TimeoutError:
                stat.timeout_rounds += 1
                stat.last_error = f"timeout > {spec.timeout_s}s（结果作废）"
                report.models_failed += 1
                report.errors.append(f"{spec.model_id}: timeout")
                logger.warning("multi: 模型 %s 软超时（%ss），结果作废；"
                               "线程自然结束后才恢复参与", spec.model_id, spec.timeout_s)
            except Exception as exc:  # noqa: BLE001
                stat.failed_rounds += 1
                stat.last_error = f"{type(exc).__name__}: {exc}"
                report.models_failed += 1
                report.errors.append(f"{spec.model_id}: {stat.last_error}")
                logger.warning("multi: 模型 %s 失败：%s", spec.model_id, exc)
            finally:
                # 超时的模型保持 inflight（线程未结束，下一轮跳过）；完成的才释放。
                if future.done():
                    self._inflight.discard(spec.model_id)

        writer.touch()
        self._finish_round(report)
        return report

    def _finish_round(self, report: RoundReport) -> None:
        if self._audit is not None and self._audit_pending_round is not None:
            snapshots, rows_by_code, scores_by_code = self._audit_pending_round
            self._audit_pending_round = None
            try:
                self._audit.observe_round(
                    snapshots=snapshots,
                    rows_by_code=rows_by_code,
                    scores_by_code=scores_by_code,
                )
            except Exception:  # noqa: BLE001 - 审计失败不阻断主流程
                logger.warning("multi: 打分审计本轮失败（跳过）", exc_info=True)
        with self._lock:
            self._last_round_at = self._now_s()
            # 告警口径（§7）：池非空但无任何输出才计数；空池/段缺失轮不计。
            if report.pool_size and report.models_ok == 0:
                self._rounds_without_output += 1
                if self._rounds_without_output >= self.empty_alarm_rounds:
                    logger.error(
                        "multi: 连续 %d 轮无任何模型输出（告警阈值 %d）",
                        self._rounds_without_output, self.empty_alarm_rounds)
            else:
                self._rounds_without_output = 0
        self._write_status(report)

    def _ensure_audit(self, trade_date: str):
        """懒加载审计器；未开开关时只判一次环境变量。"""
        if self._audit is not None:
            self._audit.set_trade_date(trade_date)
            return self._audit
        if self._audit_disabled:
            return None
        from ..audit.score_audit import ScoreAudit, audit_enabled

        if not audit_enabled():
            self._audit_disabled = True
            return None
        self._audit = ScoreAudit(self.immutable_db, trade_date)
        return self._audit

    def close(self) -> None:
        if self._audit is not None:
            self._audit.close()
            self._audit = None
        if self._writer is not None:
            self._writer.close()
            self._writer = None
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    def run_forever(self, *, stop: Optional[threading.Event] = None) -> None:
        """上一轮完成后等 round_interval 再来（D6，不重叠）。"""
        stop = stop or threading.Event()
        while not stop.is_set():
            try:
                self.run_round()
            except Exception:  # noqa: BLE001 - 主循环不可死
                logger.exception("multi: 轮异常（跳过，下一轮继续）")
            if stop.wait(self.round_interval):
                break
