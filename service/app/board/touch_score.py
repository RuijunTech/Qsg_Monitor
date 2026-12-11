"""触板按需打分：首次触板当刻用因子段现算一次分，写缓存 / 分数表 / 池表。

# 为什么需要它

看板的「触板」是逐 tick 判定的（``main._consume_tick``），而出分是 Runner 按
``QSG_SCORE_INTERVAL``（默认 5s 墙钟）读「池表并集 + 距涨停 3% 候选」后统一算的。
快速回放时两条节奏会被拉得很开：

- 票刚触板时还不在池表里，Runner 这一轮根本没给它打分；
- 等 Runner 下一轮出分时，回放行情可能已经推进了几十分钟，分数与触板时刻不对齐。

而 Rust 因子宿主是**先写因子段、再写 stdout tick**，所以 Python 收到触板 tick 时，
该票的因子值已经在共享内存里了 —— 可以直接读因子行、调一次准入模型，得到
「触板当刻」的分数，不再等 Runner、也不再依赖 3% 预候选。

# 口径（与产品确认）

1. **只算第一次**：每只票每天首次触板触发一次；读不到因子行 / ``ts_event`` 与
   tick 对不上（>5s）直接放弃，**不重试**（后续触板也不再尝试）。
2. **逐 tick**：入口在 ``_consume_tick``，只在 ``price >= upper_limit`` 的 tick 上
   做 O(1) 判定并入队；读因子段与模型推理都在后台线程串行执行。
3. **不改入池条件**：ST / 一字板 / 昨日涨停状态 / ``>=09:31`` 等仍由
   ``write_intraday_snapshot`` 判定；这里只负责把分数算出来并落库。
4. **落库口径**：写 ``model_score_latest`` 时 ``input_ts`` 用触板 tick 的当日时间
   （``tick_ns``）补上交易日换算成 **epoch 毫秒**，``ModelScoreWriter`` 内部再 /1000
   存成 epoch 秒；``produced_at`` 用**墙钟毫秒**（UPSERT 的 ``produced_at`` 比较是
   墙钟口径）。
5. **没有先后**：与 Runner 写同一 key 时后写覆盖，不做优先级；``release_id`` 留空。
6. **回放切换清空**：``reset(date)`` 清掉该日缓存与「已尝试」latch，并推进一代
   generation，让队列里上一轮的旧事件直接失效。
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from zoneinfo import ZoneInfo

from ..quote.codes import to_ts_code
from ..runner.factor_snapshot import FactorReading, FactorSnapshot
from ..runner.pipeline import _group_by_symbol
from ..scoring.multi_consumer import ModelScoreWriter
from ..scoring.score_segment_v2 import FLAG_VALID, ScoreFrameV2

logger = logging.getLogger("qsg.touch_score")

_TZ = ZoneInfo("Asia/Shanghai")

# 因子 ``ts_event`` 与触板 tick 的市场时间容差（与 audit.live_audit 一致）。
FEATURE_TS_TOLERANCE_S = 5
# 事件队列上限（首次触板每天 ~100-200 次，正常远达不到）。
QUEUE_MAX = 4096

_singleton: Optional["TouchScore"] = None
_singleton_lock = threading.Lock()

# 盘中表入池窗口起点（09:31:00 当日纳秒），懒加载避免 board 包循环导入。
_intraday_start_ns: Optional[int] = None


def _intraday_start() -> int:
    global _intraday_start_ns
    if _intraday_start_ns is None:
        from ._snapshot_common import INTRADAY_START_NS

        _intraday_start_ns = INTRADAY_START_NS
    return _intraday_start_ns


def _num(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _hms_to_ns(text: Any) -> int:
    """``HH:MM:SS[.mmm]`` → 当日纳秒；非法/空返回 0（口径同 ``market.snapshot``）。"""
    try:
        hms, _, frac = str(text or "").partition(".")
        h, m, s = (int(part) for part in hms.split(":"))
        ms = int((frac + "000")[:3]) if frac else 0
        return ((h * 3600 + m * 60 + s) * 1000 + ms) * 1_000_000
    except (TypeError, ValueError):
        return 0


def _hms_seconds(text: str) -> int:
    hms, _, _frac = str(text).partition(".")
    hour, minute, second = (int(part) for part in hms.split(":"))
    return hour * 3600 + minute * 60 + second


def _epoch_ms(trade_date: str, tick_ns: int) -> int:
    """当日纳秒（``HH:MM:SS`` 口径）→ 该交易日对应的 epoch 毫秒。

    ``model_score_latest.input_ts`` 存的是**带日期的市场时间**（Runner 写
    ``ts_event // 1e6``），而触板 tick 的 ``tick_ns`` 是当日纳秒，必须补上日期。
    """
    try:
        midnight = datetime.strptime(trade_date, "%Y%m%d").replace(tzinfo=_TZ)
    except ValueError:
        return 0
    return int(midnight.timestamp() * 1000) + tick_ns // 1_000_000


def _feature_ts_ok(feature_ts: Any, tick_time: str | None) -> bool:
    """因子 ``ts_event`` 与触板 tick 的市场时间差是否可接受（<= 5 秒）。

    与 ``audit.live_audit._feature_ts_ok`` 同口径：避免拿别的时刻的因子行打分。
    """
    if not isinstance(feature_ts, int) or not tick_time:
        return False
    try:
        event_sec = _hms_seconds(tick_time)
    except (TypeError, ValueError):
        return False
    dt = datetime.fromtimestamp(feature_ts / 1e9, tz=_TZ)
    feature_sec = dt.hour * 3600 + dt.minute * 60 + dt.second
    return abs(feature_sec - event_sec) <= FEATURE_TS_TOLERANCE_S


def _default_factor_segment() -> str:
    return (
        os.getenv("QSG_SCORE_AUDIT_FACTOR_SEGMENT", "").strip()
        or os.getenv("QSG_FACTOR_SEGMENT_LIVE", "").strip()
        or os.getenv("QSG_FACTOR_SEGMENT", "").strip()
        or "qsg_factors_live_step1"
    )


def _default_model_dir() -> str:
    models_root = os.getenv("QSG_MODELS_ROOT", "service/models")
    return (
        os.getenv("QSG_TOUCH_SCORE_MODEL_DIR", "").strip()
        or os.getenv("QSG_SCORE_AUDIT_MODEL_DIR", "").strip()
        or os.path.join(models_root, "limit_up_v3", "v1", "model")
    )


def _admission_output() -> Optional[tuple[str, str]]:
    """registry 里的准入列（``model_id.output_name``）；为空 → 整条链路不启用。"""
    try:
        from . import sources

        value = sources.load_admission_output() or ""
    except Exception as exc:  # noqa: BLE001 - 读不到 registry 只降级
        logger.debug("touch score: 读取准入模型失败：%s", exc)
        return None
    if "." not in value:
        return None
    model_id, _, output = value.partition(".")
    if not model_id or not output:
        return None
    return model_id, output


class TouchScore:
    """首次触板按需打分 worker（单例由 :func:`start` 管理）。"""

    def __init__(
        self,
        *,
        factor_segment: str,
        model_dir: str,
        immutable_db: str,
        model_id: str,
        output_name: str,
        snapshot_update: Optional[Callable[[str], Any]] = None,
    ) -> None:
        self.factor_segment = factor_segment
        self.model_dir = Path(model_dir)
        self.model_version = self.model_dir.parent.name or ""
        self.immutable_db = immutable_db
        self.model_id = model_id
        self.output_name = output_name
        self.snapshot_update = snapshot_update

        self._queue: queue.Queue = queue.Queue(maxsize=QUEUE_MAX)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="qsg-touch-score", daemon=True
        )
        # (date, ts_code, model_id, output) → (value, input_ts_ms)
        self._scores: dict[tuple[str, str, str, str], tuple[float, int]] = {}
        # (date, ts_code)：当天首次触板已尝试（成功/失败都算，不重试）。
        self._attempted: set[tuple[str, str]] = set()
        self._lock = threading.RLock()
        # 回放切换时 +1：队列里上一轮的旧事件据此失效。
        self._generation = 0
        self._model = None
        # 模型加载失败只尝试一次（与「不重试」口径一致）。
        self._model_failed = False
        self._snapshot: Optional[FactorSnapshot] = None
        self._stopped = False

    # ── 对外 ────────────────────────────────────────────────────────────

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout=10)
        self._close_snapshot()

    def emit_tick(self, tick: Any, trade_date: str) -> None:
        """逐 tick 入口：O(1) 判触板 + 首次去重 + 入队。"""
        if not trade_date:
            return
        price = _num(getattr(tick, "price", None))
        upper = _num(getattr(tick, "upper_limit", None))
        if price is None or upper is None or upper <= 0 or price < upper:
            return
        tick_time = str(getattr(tick, "time", "") or "")
        tick_ns = _hms_to_ns(tick_time)
        if tick_ns <= 0 or tick_ns < _intraday_start():
            return  # 09:31 前（含 09:30 竞价撮合尾巴）不算盘中触板
        code = str(getattr(tick, "code", "") or "")
        if not code:
            return
        try:
            ts_code = to_ts_code(code)
        except ValueError:
            return
        key = (trade_date, ts_code)
        with self._lock:
            if key in self._attempted:
                return
            self._attempted.add(key)
            generation = self._generation
        event = {
            "trade_date": trade_date,
            "ts_code": ts_code,
            "tick_time": tick_time,
            "tick_ns": tick_ns,
            "price": price,
            "upper_limit": upper,
            "generation": generation,
        }
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            # 已记 attempted：按「只算第一次」口径不再重试，仅告警。
            logger.warning("touch score: 队列满，丢弃首次触板事件 %s", ts_code)

    def probs(self, trade_date: str) -> dict[str, float]:
        """当日触板现算分 ``{ts_code: value}``（给写侧分数通道 / 立即落表用）。"""
        with self._lock:
            return {
                code: value
                for (date, code, model_id, output), (value, _ts) in self._scores.items()
                if date == trade_date
                and model_id == self.model_id
                and output == self.output_name
            }

    def reset(self, trade_date: str) -> None:
        """回放切换：清该日缓存与「已尝试」latch，并让队列中旧事件失效。"""
        with self._lock:
            self._generation += 1
            if trade_date:
                self._scores = {
                    key: value
                    for key, value in self._scores.items()
                    if key[0] != trade_date
                }
                self._attempted = {
                    key for key in self._attempted if key[0] != trade_date
                }
            else:
                self._scores.clear()
                self._attempted.clear()

    # ── 后台线程 ────────────────────────────────────────────────────────

    def _run(self) -> None:
        logger.info(
            "touch score: 启动（factor=%s model=%s admission=%s.%s）",
            self.factor_segment,
            self.model_dir,
            self.model_id,
            self.output_name,
        )
        while not self._stop.is_set():
            try:
                event = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if event is None:
                break
            try:
                self._process(event)
            except Exception:  # noqa: BLE001 - 单条失败不影响后续触板
                logger.warning("touch score: 处理触板事件失败", exc_info=True)
        self._close_snapshot()

    def _process(self, event: Mapping[str, Any]) -> bool:
        """一次触板：读因子行 → 打分 → 写缓存 → 写分数表 → 触发一次表更新。"""
        if not isinstance(event, Mapping):
            return False
        if event.get("generation") != self._generation:
            return False  # 回放已切换，旧事件作废
        trade_date = str(event.get("trade_date") or "")
        ts_code = str(event.get("ts_code") or "")
        tick_time = str(event.get("tick_time") or "")
        tick_ns = int(event.get("tick_ns") or 0)
        if not trade_date or not ts_code or tick_ns <= 0:
            return False
        key = (trade_date, ts_code, self.model_id, self.output_name)
        with self._lock:
            if key in self._scores:
                return False  # 已有分（Runner 或本机制），不重复算
        if self._model is None:
            if self._model_failed:
                return False
            try:
                self._model = _load_model(self.model_dir)
            except Exception:  # noqa: BLE001 - 模型不可用 → 整条链路降级
                self._model_failed = True
                logger.warning(
                    "touch score: 模型加载失败，停止补分：%s", self.model_dir, exc_info=True
                )
                return False
        row = self._read_row(ts_code, tick_time)
        if row is None:
            return False  # 因子行缺失 / 与触板 tick 对不上：放弃（不重试）
        value = self._score(ts_code, row, trade_date)
        if value is None:
            return False
        input_ts_ms = _epoch_ms(trade_date, tick_ns)
        if input_ts_ms <= 0:
            return False
        with self._lock:
            self._scores[key] = (value, input_ts_ms)
        self._write_score(trade_date, ts_code, value, input_ts_ms)
        self._notify_snapshot(trade_date)
        return True

    def _read_row(self, ts_code: str, tick_time: str) -> Optional[dict[str, Any]]:
        """读因子段中该票的行（只读一次，不重试）。"""
        try:
            if self._snapshot is None:
                self._snapshot = FactorSnapshot(self.factor_segment)
            reading = self._snapshot.read()
        except Exception:  # noqa: BLE001 - 段不可用：关掉，下次重建
            self._close_snapshot()
            return None
        if not reading.values:
            return None
        # 只保留该 symbol 的槽，避免为全市场 5000+ 票逐字段展开。
        filtered = FactorReading(
            values={k: v for k, v in reading.values.items() if k[1] == ts_code},
            signature=reading.signature,
            stable=reading.stable,
            slot_count=reading.slot_count,
            slot_size=reading.slot_size,
            changed=None,
        )
        row = _group_by_symbol(filtered).get(ts_code)
        if row is None:
            return None
        if not _feature_ts_ok(row.get("ts_event"), tick_time):
            return None
        return row

    def _score(
        self, ts_code: str, row: Mapping[str, Any], trade_date: str
    ) -> Optional[float]:
        if self._model is None:
            return None
        date_int = int(trade_date) if trade_date.isdigit() else 0
        try:
            out = self._model.predict([row], date_int)
        except Exception as exc:  # noqa: BLE001 - 模型异常只影响这一只
            logger.debug("touch score: 模型出分失败 %s: %s", ts_code, exc)
            return None
        for item in out:
            if str(item.get("ts_code") or "") != ts_code:
                continue
            value = _num(item.get(self.output_name))
            if value is not None:
                return value
        return None

    def _write_score(
        self, trade_date: str, ts_code: str, value: float, input_ts_ms: int
    ) -> None:
        """UPSERT 一行 ``model_score_latest``（与 Runner 同一张表/同一 key）。"""
        try:
            frame = ScoreFrameV2(
                seq=0,
                flags=FLAG_VALID,
                trade_date=int(trade_date),
                ts_code=ts_code,
                model_id=self.model_id,
                model_version=self.model_version,
                input_ts=input_ts_ms,
                # produced_at 必须用墙钟：UPSERT 的 new>=old 比较是墙钟口径。
                produced_at=int(time.time() * 1000),
                release_id="",
                task_id="",
                outputs=((self.output_name, float(value)),),
            )
            ModelScoreWriter(self.immutable_db).upsert_frames([frame])
        except Exception:  # noqa: BLE001 - 落库失败不影响内存分/看板
            logger.warning(
                "touch score: 写分数表失败 date=%s code=%s", trade_date, ts_code, exc_info=True
            )

    def _notify_snapshot(self, trade_date: str) -> None:
        if self.snapshot_update is None:
            return
        try:
            self.snapshot_update(trade_date)
        except Exception:  # noqa: BLE001 - 表更新失败不影响下次触板
            logger.warning("touch score: 触板落表失败 date=%s", trade_date, exc_info=True)

    def _close_snapshot(self) -> None:
        snapshot, self._snapshot = self._snapshot, None
        if snapshot is not None:
            try:
                snapshot.close()
            except Exception:  # noqa: BLE001
                pass


def _load_model(model_dir: Path):
    from ..models.pkl249 import load_model as load_pkl249

    return load_pkl249(model_dir)


# ── 模块级单例入口（供 main / signal_ingest 调用）──────────────────────────


def start(
    *,
    factor_segment: str | None = None,
    model_dir: str | None = None,
    immutable_db: str | None = None,
    snapshot_update: Optional[Callable[[str], Any]] = None,
) -> Optional[TouchScore]:
    """启动单例；准入列缺失时返回 ``None``（整条链路不启用）。"""
    global _singleton
    with _singleton_lock:
        if _singleton is not None:
            return _singleton
        admission = _admission_output()
        if admission is None:
            logger.info("touch score: 无准入模型（admission_output 为空），不启用")
            return None
        if immutable_db is None:
            from . import sources

            immutable_db = sources.immutable_db_path()
        model_id, output_name = admission
        worker = TouchScore(
            factor_segment=factor_segment or _default_factor_segment(),
            model_dir=model_dir or _default_model_dir(),
            immutable_db=immutable_db,
            model_id=model_id,
            output_name=output_name,
            snapshot_update=snapshot_update,
        )
        worker.start()
        _singleton = worker
        return worker


def stop() -> None:
    global _singleton
    with _singleton_lock:
        worker, _singleton = _singleton, None
    if worker is not None:
        worker.stop()


def reset(trade_date: str) -> None:
    worker = _singleton
    if worker is not None:
        worker.reset(trade_date)


def emit_tick(tick: Any, trade_date: str) -> None:
    """逐 tick 入口（未启动时 no-op）。"""
    worker = _singleton
    if worker is not None:
        worker.emit_tick(tick, trade_date)


def probs(trade_date: str) -> dict[str, float]:
    worker = _singleton
    return worker.probs(trade_date) if worker is not None else {}
