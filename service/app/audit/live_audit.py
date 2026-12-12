"""事件触发审计：在「首次触板 / 首次炸板 / 首次入池」当刻现算分数 + 249 参数。

与 ``score_audit.py``（Runner 每轮采样）的区别：

- 触板/炸板：``main._consume_tick`` 在**每一条 tick** 上推进一个逐票状态机：
  （**只写 jsonl 审计日志**；``limit_up_first_log`` 表改由**收盘**从盘中快照表
  导入建行（``app.audit.snapshot_import``），再由 ``app.audit.close_fill`` 用
  冻结因子段统一覆盖 249 参数与收盘口径分数，``eval_mode='close'``）

  首次 ``price >= upper_limit`` 入队 ``first_touch``；首次触板之后第一次
  ``price < upper_limit`` 入队 ``first_break``（不看 bid_v1）。窗口限定在连续竞价
  ``[start_time, end_time)``（默认 09:30:00~14:57:00，竞价两头都不算）。
  首次炸板之后 latch DONE，再触板/再炸板都不再记录。
- 入池：``board._snapshot_common`` 在**首次 INSERT** 时把当时的 ``pct_chg`` /
  ``tick_ns`` / 准入分数入队；不是等 Runner 下一轮读表。
- 249 参数/分数：后台线程收到事件后读一次因子段，用 ``limit_up_v3`` 现算；
  日志同时写 ``feature_ts_event_ns``，便于判断因子相对事件 tick 的滞后。

默认关闭：``QSG_SCORE_AUDIT=1`` 时由 ``main`` lifespan 启动。
"""
from __future__ import annotations

import json
import logging
import math
import os
import queue
import sqlite3
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional

from ..persistence.limit_up_log import (
    EVENT_FIRST_BREAK,
    EVENT_FIRST_TOUCH,
)
from ..quote.codes import to_ts_code
from ..runner.factor_snapshot import FactorSnapshot
from ..runner.pipeline import _group_by_symbol
from ..score.pkl249.feature_map import SPECS

logger = logging.getLogger("qsg.audit.live")
_TZ = timezone(timedelta(hours=8))
_REPO_ROOT = Path(__file__).resolve().parents[3]
_TRUE = {"1", "true", "yes", "on"}

_worker: Optional["LiveAudit"] = None
_worker_lock = threading.Lock()


def _seal_prob_threshold() -> float:
    """分数驱动入池的分数门槛，与 `app.board._snapshot_common.ADMIT_SEAL_PROB` / 审计口径同源。"""
    return float(os.getenv("QSG_SCORE_AUDIT_SEAL_PROB", "0.8"))


def audit_enabled() -> bool:
    return os.getenv("QSG_SCORE_AUDIT", "").strip().lower() in _TRUE


def _num(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _hms(ns: Any) -> str:
    try:
        value = int(ns)
    except (TypeError, ValueError):
        return ""
    if value <= 0:
        return ""
    secs = value // 1_000_000_000
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _clean(value: Any) -> Any:
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, str)):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return number if math.isfinite(number) else None


def _feature_payload(row: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        return {"feature_count": 0, "feature_missing": len(SPECS), "features": None}
    features: dict[str, Any] = {}
    present = 0
    for spec in SPECS:
        value = None
        for key in spec.row_keys:
            if key in row:
                value = _num(row[key])
                break
        features[spec.row_key] = value
        if value is not None:
            present += 1
    return {
        "feature_count": present,
        "feature_missing": len(SPECS) - present,
        "features": features,
    }


def _relative_gain_ratio(
    price: Optional[float], pre_close: Optional[float], upper_limit: Optional[float]
) -> Optional[float]:
    if price is None or pre_close is None or upper_limit is None:
        return None
    if price <= 0 or pre_close <= 0 or upper_limit <= pre_close:
        return None
    return (price - pre_close) / (upper_limit - pre_close)


# ── 触板 / 炸板状态机（纯函数，便于单测）──────────────────────────────
#
# 口径（与看板 ``is_sealed`` 不同：这里刻意不看 bid_v1）：
# - 事件窗口 ``start_time <= tick_time < end_time``（默认 09:30:00~14:57:00，
#   开盘竞价与收盘集合竞价都排除）；
# - 首次 ``price >= upper_limit - 1e-6`` → ``first_touch``；
# - 首次触板之后，第一次 ``price < upper_limit - 1e-6`` → ``first_break``；
# - 炸板后 latch DONE，后续再触板/再炸板全部忽略。
PHASE_IDLE = "idle"
PHASE_TOUCHED = "touched"
PHASE_DONE = "done"

#: 价格比较容差（价格在 MDBX/JSON 里是 4 位小数，1e-6 不会跨过真实价位）
_PRICE_EPS = 1e-6


def classify_tick(
    *,
    phase: str,
    price: Any,
    upper_limit: Any,
    tick_time: str,
    start_time: str,
    end_time: str,
) -> tuple[str, Optional[str]]:
    """推进一票的状态机，返回 ``(新状态, 事件类型或 None)``。

    事件类型是内部队列口径：``"touch"`` / ``"break"``。
    """
    if tick_time and (tick_time < start_time or tick_time >= end_time):
        return phase, None
    px = _num(price)
    ul = _num(upper_limit)
    if px is None or px <= 0 or ul is None or ul <= 0:
        return phase, None
    if phase == PHASE_DONE:
        return phase, None
    if phase == PHASE_IDLE:
        if px < ul - _PRICE_EPS:
            return phase, None
        return PHASE_TOUCHED, "touch"
    # TOUCHED
    if px < ul - _PRICE_EPS:
        return PHASE_DONE, "break"
    return phase, None


class LiveAudit:
    """单后台线程：事件队列 → 读因子段 → 模型出分 → JSONL。"""

    def __init__(
        self,
        *,
        factor_segment: str | Path,
        model_dir: str | Path,
        immutable_db: str | Path,
        output_path: str | Path | None = None,
        model_id: str = "limit_up_v3",
        output_name: str = "seal_prob",
        start_time: str = "09:30:00",
        end_time: str = "14:57:00",
        retries: int = 40,
    ) -> None:
        self.factor_segment = Path(factor_segment)
        self.model_dir = Path(model_dir)
        self.immutable_db = Path(immutable_db)
        self.model_id = model_id
        self.output_name = output_name
        self.model_version = Path(model_dir).parent.name or ""
        self.start_time = start_time
        self.end_time = end_time
        self.retries = retries
        self.output_path = Path(output_path) if output_path else None
        self._queue: queue.Queue = queue.Queue(maxsize=20000)
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, name="qsg-live-audit", daemon=True
        )
        self._model = None
        self._snapshot = None
        self._date = ""
        self._fh = None
        self._names: dict[str, str] = {}
        # 逐票触板/炸板状态：(trade_date, code) → PHASE_*。炸板后 latch DONE。
        self._phases: dict[tuple[str, str], str] = {}
        # 当前状态所属交易日（跨日时清理旧日期，避免长跑无界增长）。
        self._state_date = ""
        self._admit_pending: set[tuple[str, str, str]] = set()
        self._admit_seen: set[tuple[str, str, str]] = set()
        self._lock = threading.Lock()
        self._counts = {"limit_up_score": 0, "limit_up_break": 0, "pool_admit": 0}

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        self._thread.join(timeout=10)
        if self._snapshot is not None:
            try:
                self._snapshot.close()
            except Exception:  # noqa: BLE001
                pass
            self._snapshot = None
        with self._lock:
            if self._fh is not None:
                self._fh.close()
                self._fh = None

    # ── 入队（调用方在行情/看板线程）────────────────────────────────────

    def enqueue_tick(self, tick: Any, trade_date: str) -> None:
        """逐 tick 推进入口：触板/炸板判定是 O(1)，不读因子段、不跑模型。"""
        event = self._classify(tick, trade_date)
        if event is not None:
            self._put(event)

    def _classify(self, tick: Any, trade_date: str) -> Optional[dict[str, Any]]:
        """推进该票状态机；命中事件时返回入队 payload，否则 None。"""
        code = str(getattr(tick, "code", "") or "")
        if not code or not trade_date:
            return None
        # tick.code 是 6 位纯代码；因子段/模型/stock_basic 都用带后缀的 ts_code。
        try:
            ts_code = to_ts_code(code)
        except ValueError:
            ts_code = code
        tick_time = str(getattr(tick, "time", "") or "")
        price = _num(getattr(tick, "price", None))
        upper = _num(getattr(tick, "upper_limit", None))
        key = (trade_date, code)
        with self._lock:
            if self._state_date != trade_date:
                self._state_date = trade_date
                self._prune_dates_locked(trade_date)
            phase, kind = classify_tick(
                phase=self._phases.get(key, PHASE_IDLE),
                price=price,
                upper_limit=upper,
                tick_time=tick_time,
                start_time=self.start_time,
                end_time=self.end_time,
            )
            if kind is None:
                return None
            self._phases[key] = phase
        return {
            "type": kind,
            "trade_date": trade_date,
            "code": code,
            "ts_code": ts_code,
            "tick_time": tick_time,
            "price": price,
            "pre_close": _num(getattr(tick, "pre_close", None)),
            "upper_limit": upper,
            "open": _num(getattr(tick, "open", None)),
            "high": _num(getattr(tick, "high", None)),
            "low": _num(getattr(tick, "low", None)),
            "amount": _num(getattr(tick, "acc_turover", None)),
            "bid_p1": _num(getattr(tick, "bid_p1", None)),
            "bid_v1": _clean(getattr(tick, "bid_v1", None)),
            "ask_p1": _num(getattr(tick, "ask_p1", None)),
            "ask_v1": _clean(getattr(tick, "ask_v1", None)),
        }

    def _prune_dates_locked(self, trade_date: str) -> None:
        """只保留当前交易日的状态（调用方需持锁）。"""
        self._phases = {k: v for k, v in self._phases.items() if k[0] == trade_date}
        self._admit_seen = {k for k in self._admit_seen if k[0] == trade_date}
        self._admit_pending = {k for k in self._admit_pending if k[0] == trade_date}

    def reset(self, trade_date: str) -> None:
        """清掉某交易日的状态（回放重跑时调用；空日期 = 全清）。"""
        with self._lock:
            if trade_date:
                self._prune_dates_locked(trade_date)
            else:
                self._phases.clear()
                self._admit_seen.clear()
                self._admit_pending.clear()
            if not trade_date or self._state_date == trade_date:
                self._state_date = ""

    def enqueue_admit(self, event: Mapping[str, Any]) -> None:
        code = str(event.get("ts_code") or "")
        table = str(event.get("table") or "")
        trade_date = str(event.get("trade_date") or "")
        if not code or not table or not trade_date:
            return
        tick_time = str(event.get("tick_time") or "")
        if tick_time and tick_time < self.start_time:
            return
        key = (trade_date, table, code)
        with self._lock:
            if key in self._admit_seen or key in self._admit_pending:
                return
            self._admit_pending.add(key)
        payload = dict(event)
        payload["type"] = "admit"
        payload["ts_code"] = code
        payload["table"] = table
        payload["trade_date"] = trade_date
        self._put(payload)

    def _put(self, event: Mapping[str, Any]) -> None:
        try:
            self._queue.put_nowait(dict(event))
        except queue.Full:
            logger.warning("live audit: 队列满，丢弃事件 %s", event.get("type"))

    # ── 后台线程 ─────────────────────────────────────────────────────────

    def _run(self) -> None:
        logger.info("live audit: 启动（factor=%s model=%s）", self.factor_segment, self.model_dir)
        try:
            from ..models.pkl249 import load_model as load_pkl249

            self._model = load_pkl249(self.model_dir)
            logger.info("live audit: 模型已加载 %s", self.model_dir)
        except Exception as exc:  # noqa: BLE001 - 审计失败不影响主链路
            logger.error("live audit: 模型加载失败，事件将只记参数不记分数：%s", exc)
        while not self._stop.is_set():
            try:
                event = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if event is None:
                break
            try:
                if event.get("type") in ("touch", "break"):
                    self._process_limit(event)
                elif event.get("type") == "admit":
                    self._process_admit(event)
            except Exception:  # noqa: BLE001
                logger.warning("live audit: 处理事件失败 %s", event, exc_info=True)
            finally:
                self._queue.task_done()
        # 收尾：把队列里剩余事件处理完
        while True:
            try:
                event = self._queue.get_nowait()
            except queue.Empty:
                break
            if event is None:
                continue
            try:
                if event.get("type") in ("touch", "break"):
                    self._process_limit(event)
                elif event.get("type") == "admit":
                    self._process_admit(event)
            except Exception:  # noqa: BLE001
                pass
            finally:
                self._queue.task_done()
        logger.info("live audit: 停止（%s）", self._counts)

    # ── 事件处理 ─────────────────────────────────────────────────────────

    def _process_limit(self, event: Mapping[str, Any]) -> None:
        """处理首次触板 / 首次炸板：同一套 249 参数 + 模型分 + 落盘。"""
        is_break = str(event.get("type") or "touch") == "break"
        event_type = EVENT_FIRST_BREAK if is_break else EVENT_FIRST_TOUCH
        # 因子段/模型/stock_basic 的键都是带后缀 ts_code；老事件只有 6 位 code。
        code = str(event.get("ts_code") or event["code"])
        # 收盘口径：这里只写**事件元数据**，不读因子段、不出分。
        # 盘中因子段可能还没发布全部信号（实测 09:38:33 只有 43/249 列有值）；
        # 收盘后由 close_main 阶段 1.5（audit/close_fill.py）用冻结段统一覆盖
        # 249 参数与 seal_prob，并置 eval_mode='close'。
        row = None
        feature_ts = None
        score = None
        price = _num(event.get("price"))
        pre_close = _num(event.get("pre_close"))
        upper = _num(event.get("upper_limit"))
        pct_chg = _num(event.get("pct_chg"))
        if pct_chg is None and price is not None and pre_close and pre_close > 0:
            pct_chg = round((price / pre_close - 1) * 100, 2)
        record = {
            "event": "limit_up_break" if is_break else "limit_up_score",
            "event_type": event_type,
            "trade_date": event["trade_date"],
            "ts_code": code,
            "name": self._name(event["trade_date"], code),
            "tick_time": event.get("tick_time") or "",
            "price": price,
            "pre_close": pre_close,
            "upper_limit": upper,
            "pct_chg": pct_chg,
            "relative_gain_ratio": _relative_gain_ratio(price, pre_close, upper),
            "open": _num(event.get("open")),
            "high": _num(event.get("high")),
            "low": _num(event.get("low")),
            "amount": _num(event.get("amount")),
            "bid_p1": _num(event.get("bid_p1")),
            "bid_v1": _clean(event.get("bid_v1")),
            "ask_p1": _num(event.get("ask_p1")),
            "ask_v1": _clean(event.get("ask_v1")),
            "model_id": self.model_id,
            "model_version": self.model_version,
            "score_output": self.output_name,
            "score": score,
            "score_available": score is not None,
            "feature_ts_event_ns": _clean(feature_ts),
            "source": "tick_first_break" if is_break else "tick_first_touch",
            "logged_at": datetime.now(_TZ).isoformat(),
            "eval_mode": "event",
            **_feature_payload(row),
        }
        self._write(record)
        # 注意：不再写 `limit_up_first_log` 表——盘中记录已取消，该表由收盘阶段的
        # 快照表导入（app.audit.snapshot_import）建行，jsonl 仍保留事件当刻全量信息。
        self._counts["limit_up_break" if is_break else "limit_up_score"] += 1

    def _process_admit(self, event: Mapping[str, Any]) -> None:
        table = str(event["table"])
        code = str(event["ts_code"])
        trade_date = str(event["trade_date"])
        key = (trade_date, table, code)
        with self._lock:
            if key in self._admit_seen:
                self._admit_pending.discard(key)
                return
        tick_time = str(event.get("tick_time") or "") or _hms(event.get("tick_ns"))
        row, feature_ts = self._read_row_with_retry(code, tick_time)
        score_at_event = self._score(
            code, row, int(event["trade_date"]) if str(event["trade_date"]).isdigit() else 0
        )
        score_used = _num(event.get("score_used"))
        score = score_used if score_used is not None else score_at_event
        price = _num(event.get("price"))
        pre_close = _num(event.get("pre_close"))
        upper = _num(event.get("upper_limit"))
        ratio = _relative_gain_ratio(price, pre_close, upper)
        channel = str(event.get("channel") or "")
        if channel:
            matched_rule = channel
        elif upper and price and price >= upper - 1e-6:
            matched_rule = "touch"
        elif (
            ratio is not None
            and ratio >= 0.7
            and score is not None
            and score >= _seal_prob_threshold()
        ):
            matched_rule = "score"
        else:
            matched_rule = "other"
        record = {
            "event": "pool_admit",
            "trade_date": event["trade_date"],
            "ts_code": code,
            "name": self._name(event["trade_date"], code),
            "table": table,
            "tick_time": tick_time,
            "tick_ns": _clean(event.get("tick_ns")),
            "price": price,
            "pre_close": pre_close,
            "upper_limit": upper,
            "pct_chg": _num(event.get("pct_chg")),
            "relative_gain_ratio": ratio,
            "model_id": self.model_id,
            "score_output": self.output_name,
            "score": score,
            "score_used": score_used,
            "score_at_event": score_at_event,
            "score_available": score is not None,
            "matched_rule": matched_rule,
            "score_driven": matched_rule == "score",
            "feature_ts_event_ns": _clean(feature_ts),
            "source": "board_first_insert",
            "logged_at": datetime.now(_TZ).isoformat(),
            **_feature_payload(row),
        }
        self._write(record)
        with self._lock:
            self._admit_seen.add(key)
            self._admit_pending.discard(key)
        self._counts["pool_admit"] += 1

    # ── 因子 / 模型 / 落盘 ────────────────────────────────────────────────

    def _read_row_with_retry(
        self, code: str, tick_time: str | None
    ) -> tuple[Optional[Mapping[str, Any]], Optional[int]]:
        row = None
        feature_ts = None
        for attempt in range(self.retries):
            try:
                # 常驻 FactorSnapshot：read() 是增量的（只解码 ver 变化的槽），
                # 避免每个事件都全表扫 536MB —— 实测会把因子宿主拖到 1x。
                if self._snapshot is None:
                    self._snapshot = FactorSnapshot(self.factor_segment)
                reading = self._snapshot.read()
                grouped = _group_by_symbol(reading)
                row = grouped.get(code)
            except Exception as exc:  # noqa: BLE001
                if attempt == 0:
                    logger.debug("live audit: 读因子段失败 %s", exc)
                if self._snapshot is not None:
                    try:
                        self._snapshot.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self._snapshot = None
                row = None
            if row is not None:
                feature_ts = row.get("ts_event")
                if _feature_ts_ok(feature_ts, tick_time) or attempt + 1 >= self.retries:
                    break
            time.sleep(0.05)
        return row, feature_ts if isinstance(feature_ts, int) else None

    def _score(
        self, code: str, row: Optional[Mapping[str, Any]], trade_date: int
    ) -> Optional[float]:
        if self._model is None or row is None:
            return None
        try:
            out = self._model.predict([row], trade_date)
        except Exception as exc:  # noqa: BLE001
            logger.debug("live audit: 模型出分失败 %s: %s", code, exc)
            return None
        for item in out:
            if str(item.get("ts_code") or "") == code:
                value = _num(item.get(self.output_name))
                if value is not None:
                    return value
        return None

    def _name(self, trade_date: str, code: str) -> str:
        if not self._names:
            self._load_names()
        return self._names.get(code, "")

    def _load_names(self) -> None:
        try:
            conn = sqlite3.connect(
                f"file:{self.immutable_db}?mode=ro", uri=True, timeout=5
            )
            try:
                rows = conn.execute(
                    "SELECT ts_code, name FROM stock_basic "
                    "WHERE name IS NOT NULL AND name != ''"
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("live audit: 读名称失败 %s", exc)
            return
        self._names = {str(code): str(name) for code, name in rows}

    def _write(self, record: Mapping[str, Any]) -> None:
        trade_date = str(record.get("trade_date") or "unknown")
        with self._lock:
            if self._fh is None or self._date != trade_date:
                if self._fh is not None:
                    self._fh.close()
                self._date = trade_date
                path = self._resolve_path(trade_date)
                path.parent.mkdir(parents=True, exist_ok=True)
                fresh = not path.exists() or path.stat().st_size == 0
                self._fh = path.open("a", encoding="utf-8", buffering=1)
                if fresh:
                    self._fh.write(
                        json.dumps(
                            {
                                "event": "schema",
                                "trade_date": trade_date,
                                "model_id": self.model_id,
                                "output_name": self.output_name,
                                "feature_count": len(SPECS),
                                "feature_names": [spec.row_key for spec in SPECS],
                            },
                            ensure_ascii=False,
                        )
                        + "\n"
                    )
            try:
                self._fh.write(
                    json.dumps(dict(record), ensure_ascii=False, allow_nan=False) + "\n"
                )
            except (TypeError, ValueError) as exc:
                logger.warning("live audit: 序列化失败 %s", exc)

    def _resolve_path(self, trade_date: str) -> Path:
        if self.output_path is not None:
            text = str(self.output_path)
            if "{date}" in text:
                return Path(text.format(date=trade_date))
            return self.output_path
        directory = os.getenv("QSG_SCORE_AUDIT_DIR", "").strip()
        root = Path(directory) if directory else _REPO_ROOT / "logs" / "score-audit"
        return root / f"score-audit-{trade_date}.jsonl"


def _feature_ts_ok(feature_ts: Any, tick_time: str | None) -> bool:
    """因子 ts_event 与事件 tick 的市场时间差是否可接受（<= 5 秒）。"""
    if not isinstance(feature_ts, int) or not tick_time:
        return False
    try:
        event_sec = _hms_seconds(tick_time)
    except (TypeError, ValueError):
        return False
    dt = datetime.fromtimestamp(feature_ts / 1e9, tz=_TZ)
    feature_sec = dt.hour * 3600 + dt.minute * 60 + dt.second
    return abs(feature_sec - event_sec) <= 5


def _hms_seconds(text: str) -> int:
    """``HH:MM:SS[.mmm]`` → 当日秒数（吞掉小数部分）。"""
    hms, _, _frac = str(text).partition(".")
    hour, minute, second = (int(part) for part in hms.split(":"))
    return hour * 3600 + minute * 60 + second


def start(**kwargs: Any) -> Optional[LiveAudit]:
    """启动单例；已启动则直接返回。"""
    global _worker
    if not audit_enabled():
        return None
    with _worker_lock:
        if _worker is not None:
            return _worker
        _worker = LiveAudit(**kwargs)
        _worker.start()
        return _worker


def stop() -> None:
    global _worker
    with _worker_lock:
        worker, _worker = _worker, None
    if worker is not None:
        worker.stop()


def emit_tick(tick: Any, trade_date: str) -> None:
    """逐 tick 入口（触板/炸板都在这里判定）。"""
    worker = _worker
    if worker is not None:
        worker.enqueue_tick(tick, trade_date)


def emit_touch(tick: Any, trade_date: str) -> None:
    """兼容旧调用名；等价于 :func:`emit_tick`。"""
    emit_tick(tick, trade_date)


def reset(trade_date: str) -> None:
    """清掉某交易日的触板/炸板状态（回放重跑时由 `QuoteControl` 调用）。"""
    worker = _worker
    if worker is not None:
        worker.reset(trade_date)


def emit_admit(event: Mapping[str, Any]) -> None:
    worker = _worker
    if worker is not None:
        worker.enqueue_admit(event)
