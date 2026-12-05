"""打分 / 入池审计：把「涨停时打分」与「入池」两个时刻的完整上下文写 JSONL。

用途（默认关闭，不影响生产）：

- 回放 20261203 这类历史日时，打开 ``QSG_SCORE_AUDIT=1``；
- 每只票**首次触板**时记一条 ``limit_up_score``：
  ts_code / name / tick 时间 / 分数 / 249 个模型参数；
- 每只票**首次进入池表**时记一条 ``pool_admit``：同样带分数与 249 参数，
  并标出本次入池走的是哪条通道（触板 / 分数驱动 / 竞价涨幅 / 其它）。

数据来源：

- 249 参数：MultiRunner 本轮喂给准入模型（``limit_up_v3``）的原始 row，
  即 ``{signal}.{field}`` 键，按 ``app.score.pkl249.feature_map.SPECS`` 取 249 列；
- 分数：准入模型的 ``seal_prob`` 输出（同一轮）；入池记录额外读
  ``model_score_latest`` 里 signal_ingest 实际消费的那一版分数；
- tick 时间：行情快照的 ``first_touch_time``（首次触板）；入池记录用池表
  ``time``（首次入池时间）；
- 名称：``immutable.db.stock_basic.name``。

输出：``logs/score-audit/score-audit-<YYYYMMDD>.jsonl``（可用
``QSG_SCORE_AUDIT_PATH`` / ``QSG_SCORE_AUDIT_DIR`` 覆盖）。
"""
from __future__ import annotations

import json
import logging
import math
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Optional

logger = logging.getLogger("qsg.audit.score")

_REPO_ROOT = Path(__file__).resolve().parents[3]
_TZ = timezone(timedelta(hours=8))

#: 入池记录默认看哪些池表（与 Runner 取池口径一致，另加竞价表）。
POOL_TABLES: tuple[str, ...] = (
    "first_board_auction_snapshot",
    "first_board_intraday_snapshot",
    "consecutive_auction_snapshot",
    "consecutive_intraday_snapshot",
    "capacity_mode_snapshot",
    "tipping_mode_snapshot",
    "user_strategy_snapshot",
)

_TRUE = {"1", "true", "yes", "on"}


def audit_enabled() -> bool:
    """环境变量开关（默认关闭）。"""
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
    """JSON 友好：NaN/Inf → None，numpy 标量 → Python 标量。"""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, str)):
        return value
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    return number if math.isfinite(number) else None


class ScoreAudit:
    """一轮一轮地观察 Runner 的输入/输出与池表变化，追加写 JSONL。"""

    def __init__(
        self,
        immutable_db: str | Path,
        trade_date: str = "",
        *,
        model_id: str = "",
        output_name: str = "",
        path: str | Path | None = None,
        gain_ratio: float | None = None,
        seal_prob: float | None = None,
        pending_ttl_rounds: int | None = None,
    ) -> None:
        self.immutable_db = Path(immutable_db)
        self.model_id = model_id or os.getenv("QSG_SCORE_AUDIT_MODEL_ID", "limit_up_v3")
        self.output_name = output_name or os.getenv("QSG_SCORE_AUDIT_OUTPUT_NAME", "seal_prob")
        # 用户口径：相对涨幅 >= 涨停幅度 × 0.7，且分数 >= 0.8 → 分数驱动入池。
        self.gain_ratio = (
            float(os.getenv("QSG_SCORE_AUDIT_GAIN_RATIO", "0.7"))
            if gain_ratio is None
            else float(gain_ratio)
        )
        self.seal_prob = (
            float(os.getenv("QSG_SCORE_AUDIT_SEAL_PROB", "0.8"))
            if seal_prob is None
            else float(seal_prob)
        )
        self.pending_ttl_rounds = int(
            pending_ttl_rounds
            if pending_ttl_rounds is not None
            else os.getenv("QSG_SCORE_AUDIT_PENDING_ROUNDS", "24")
        )
        self._path_override = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._fh = None
        self._path: Optional[Path] = None
        self._trade_date = ""
        self._round_no = 0
        self._names: dict[str, str] = {}
        self._seen_limit: set[str] = set()
        self._seen_admit: set[tuple[str, str]] = set()
        self._pending_limit: dict[str, dict[str, Any]] = {}
        self._pending_admit: dict[tuple[str, str], dict[str, Any]] = {}
        self._last_rows: dict[str, Mapping[str, Any]] = {}
        self._last_scores: dict[str, float] = {}
        self._last_snapshots: dict[str, Mapping[str, Any]] = {}
        self._counts = {"limit_up_score": 0, "pool_admit": 0}
        self.set_trade_date(trade_date)

    # ── 文件 / 日期 ───────────────────────────────────────────────────────

    def set_trade_date(self, trade_date: str) -> None:
        trade_date = str(trade_date or "")
        if trade_date == self._trade_date and self._fh is not None:
            return
        self._trade_date = trade_date
        self._round_no = 0
        self._seen_limit.clear()
        self._seen_admit.clear()
        self._pending_limit.clear()
        self._pending_admit.clear()
        self._last_rows.clear()
        self._last_scores.clear()
        self._last_snapshots.clear()
        self._counts = {"limit_up_score": 0, "pool_admit": 0}
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
        self._path = self._resolve_path(trade_date)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fresh = not self._path.exists() or self._path.stat().st_size == 0
        self._fh = self._path.open("a", encoding="utf-8", buffering=1)
        if fresh:
            self._write_schema()
        logger.info("score audit: 写 %s", self._path)

    def _resolve_path(self, trade_date: str) -> Path:
        if self._path_override is not None:
            return self._path_override
        explicit = os.getenv("QSG_SCORE_AUDIT_PATH", "").strip()
        if explicit:
            return Path(explicit.format(date=trade_date))
        directory = os.getenv("QSG_SCORE_AUDIT_DIR", "").strip()
        root = Path(directory) if directory else _REPO_ROOT / "logs" / "score-audit"
        return root / f"score-audit-{trade_date or 'unknown'}.jsonl"

    def _write_schema(self) -> None:
        from ..score.pkl249.feature_map import SPECS

        self._write(
            {
                "event": "schema",
                "trade_date": self._trade_date,
                "model_id": self.model_id,
                "output_name": self.output_name,
                "feature_count": len(SPECS),
                "feature_names": [spec.row_key for spec in SPECS],
                "gain_ratio_threshold": self.gain_ratio,
                "seal_prob_threshold": self.seal_prob,
            }
        )

    # ── 外部每轮调用 ─────────────────────────────────────────────────────

    def read_snapshots(self, segment: str | None = None) -> dict[str, Mapping[str, Any]]:
        """读一次行情快照（Runner 本轮共用；失败返回空 dict）。"""
        from ..persistence.snapshot_reader import MarketSnapshotReader

        path = (
            segment
            or os.getenv("MARKET_SNAPSHOT_SEGMENT", "/dev/shm/qsg_aggregation_snapshot")
        ).strip()
        reader = MarketSnapshotReader(path)
        if not reader.open():
            return {}
        try:
            return reader.read_snapshots()
        except Exception as exc:  # noqa: BLE001 - 审计失败不阻断打分
            logger.warning("score audit: 读行情快照失败：%s", exc)
            return {}
        finally:
            reader.close()

    def observe_round(
        self,
        *,
        snapshots: Mapping[str, Mapping[str, Any]] | None = None,
        rows_by_code: Mapping[str, Mapping[str, Any]] | None = None,
        scores_by_code: Mapping[str, float] | None = None,
    ) -> None:
        """Runner 每轮调用一次：缓存 249 参数/分数，检测涨停与入池。"""
        if self._fh is None:
            return
        with self._lock:
            self._round_no += 1
            if rows_by_code:
                self._last_rows.update(rows_by_code)
            if scores_by_code:
                self._last_scores.update(
                    {str(k): float(v) for k, v in scores_by_code.items() if _num(v) is not None}
                )

            db_scores: dict[str, float] = {}
            pool_rows: list[tuple[str, str, str, Optional[float], Optional[float]]] = []
            try:
                conn = self._connect()
                try:
                    db_scores = self._read_db_scores(conn)
                    pool_rows = self._read_pool_rows(conn)
                finally:
                    conn.close()
            except sqlite3.Error as exc:
                logger.warning("score audit: 读库失败（本轮跳过池/分数）：%s", exc)

            if snapshots:
                self._last_snapshots = dict(snapshots)
                self._collect_limit_ups(snapshots)
            if pool_rows:
                self._collect_admissions(pool_rows)

            self._drain_pending(db_scores=db_scores, scores_by_code=scores_by_code or {})

    def flush_pending(self) -> None:
        """收尾：把还没等到分数/参数的 pending 记录也写掉（缺的字段为 null）。"""
        with self._lock:
            self._drain_pending(
                db_scores={}, scores_by_code={}, force=True
            )

    def close(self) -> None:
        with self._lock:
            self.flush_pending()
            if self._fh is not None:
                try:
                    self._fh.close()
                finally:
                    self._fh = None
            if self._path is not None:
                logger.info(
                    "score audit: 关闭 %s（limit_up_score=%d, pool_admit=%d）",
                    self._path,
                    self._counts["limit_up_score"],
                    self._counts["pool_admit"],
                )

    # ── 涨停检测 ─────────────────────────────────────────────────────────

    def _collect_limit_ups(self, snapshots: Mapping[str, Mapping[str, Any]]) -> None:
        for code, snap in snapshots.items():
            if not code or code in self._seen_limit or code in self._pending_limit:
                continue
            upper = _num(snap.get("upper_limit"))
            price = _num(snap.get("price"))
            first_touch = str(snap.get("first_touch_time") or "")
            touched = bool(first_touch) or bool(
                upper and upper > 0 and price is not None and price >= upper - 1e-6
            )
            if not touched:
                continue
            self._pending_limit[code] = {
                "start_round": self._round_no,
                "snap": snap,
            }

    # ── 入池检测 ─────────────────────────────────────────────────────────

    def _collect_admissions(
        self, pool_rows: Iterable[tuple[str, str, str, Optional[float], Optional[float]]]
    ) -> None:
        for table, code, tick_time, pct_chg, price in pool_rows:
            key = (table, code)
            if key in self._seen_admit or key in self._pending_admit:
                continue
            self._pending_admit[key] = {
                "start_round": self._round_no,
                "table": table,
                "code": code,
                "tick_time": tick_time,
                "pct_chg": pct_chg,
                "price": price,
            }

    # ── pending 落盘 ──────────────────────────────────────────────────────

    def _drain_pending(
        self,
        *,
        db_scores: Mapping[str, float],
        scores_by_code: Mapping[str, float],
        force: bool = False,
    ) -> None:
        for code, item in list(self._pending_limit.items()):
            score = _score_of(
                code, scores_by_code=scores_by_code, db_scores=db_scores,
                last_scores=self._last_scores,
            )
            row = self._last_rows.get(code)
            expired = force or self._round_no - item["start_round"] >= self.pending_ttl_rounds
            if (score is None or row is None) and not expired:
                continue
            self._write_limit_up(code, item["snap"], score, row)
            self._seen_limit.add(code)
            self._pending_limit.pop(code, None)

        for key, item in list(self._pending_admit.items()):
            code = item["code"]
            score = _score_of(
                code, scores_by_code={}, db_scores=db_scores, last_scores=self._last_scores,
            )
            row = self._last_rows.get(code)
            expired = force or self._round_no - item["start_round"] >= self.pending_ttl_rounds
            if (score is None or row is None) and not expired:
                continue
            self._write_admit(item, score, row)
            self._seen_admit.add(key)
            self._pending_admit.pop(key, None)

    # ── 记录体 ────────────────────────────────────────────────────────────

    def _write_limit_up(
        self,
        code: str,
        snap: Mapping[str, Any],
        score: Optional[float],
        row: Optional[Mapping[str, Any]],
    ) -> None:
        tick_time = str(snap.get("first_touch_time") or "") or _hms(snap.get("tick_time_ns"))
        price = _num(snap.get("price"))
        pre_close = _num(snap.get("pre_close"))
        upper = _num(snap.get("upper_limit"))
        ratio = _relative_gain_ratio(price, pre_close, upper)
        self._write(
            {
                "event": "limit_up_score",
                "trade_date": self._trade_date,
                "ts_code": code,
                "name": self._name(code),
                "tick_time": tick_time,
                "tick_ns": _clean(snap.get("tick_time_ns")),
                "first_touch_time": str(snap.get("first_touch_time") or ""),
                "price": price,
                "pre_close": pre_close,
                "upper_limit": upper,
                "pct_chg": _num(snap.get("pct_chg")),
                "relative_gain_ratio": ratio,
                "is_sealed": bool(snap.get("is_sealed")),
                "seal_state": str(snap.get("seal_state") or ""),
                "model_id": self.model_id,
                "score_output": self.output_name,
                "score": score,
                "score_available": score is not None,
                **self._feature_payload(row),
            }
        )
        self._counts["limit_up_score"] += 1

    def _write_admit(
        self,
        item: Mapping[str, Any],
        score: Optional[float],
        row: Optional[Mapping[str, Any]],
    ) -> None:
        code = str(item["code"])
        table = str(item["table"])
        snap = self._last_snapshots.get(code, {})
        tick_time = str(item.get("tick_time") or "")
        price = _num(item.get("price"))
        # 池表 price 可能是对齐后的展示价；入池判据用快照原始价（若有）。
        judge_price = _num(snap.get("price")) or price
        pre_close = _num(snap.get("pre_close"))
        upper = _num(snap.get("upper_limit"))
        ratio = _relative_gain_ratio(judge_price, pre_close, upper)
        if ratio is None:
            ratio = _relative_gain_ratio(price, pre_close, upper)
        touched = bool(upper and upper > 0 and judge_price is not None and judge_price >= upper - 1e-6)
        if touched:
            matched_rule = "touch"
        elif ratio is not None and ratio >= self.gain_ratio and score is not None and score >= self.seal_prob:
            matched_rule = "score"
        elif table.endswith("_auction_snapshot") and ratio is not None and ratio >= self.gain_ratio:
            matched_rule = "auction_ratio"
        else:
            matched_rule = "other"
        self._write(
            {
                "event": "pool_admit",
                "trade_date": self._trade_date,
                "ts_code": code,
                "name": self._name(code),
                "table": table,
                "tick_time": tick_time,
                "price": price,
                "judge_price": judge_price,
                "pre_close": pre_close,
                "upper_limit": upper,
                "pct_chg": _num(item.get("pct_chg")),
                "relative_gain_ratio": ratio,
                "model_id": self.model_id,
                "score_output": self.output_name,
                "score": score,
                "score_available": score is not None,
                "matched_rule": matched_rule,
                "score_driven": matched_rule == "score",
                **self._feature_payload(row),
            }
        )
        self._counts["pool_admit"] += 1

    def _feature_payload(self, row: Optional[Mapping[str, Any]]) -> dict[str, Any]:
        from ..score.pkl249.feature_map import SPECS

        if not isinstance(row, Mapping):
            return {
                "feature_count": 0,
                "feature_missing": len(SPECS),
                "features": None,
            }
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

    # ── 基础设施 ──────────────────────────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(
            f"file:{self.immutable_db}?mode=ro", uri=True, timeout=5
        )

    def _read_db_scores(self, conn: sqlite3.Connection) -> dict[str, float]:
        out: dict[str, float] = {}
        try:
            rows = conn.execute(
                "SELECT ts_code, value FROM model_score_latest "
                "WHERE trade_date = ? AND model_id = ? AND output_name = ?",
                (self._trade_date, self.model_id, self.output_name),
            ).fetchall()
        except sqlite3.Error:
            return out
        for code, value in rows:
            number = _num(value)
            if code and number is not None:
                out[str(code)] = number
        return out

    def _read_pool_rows(
        self, conn: sqlite3.Connection
    ) -> list[tuple[str, str, str, Optional[float], Optional[float]]]:
        out: list[tuple[str, str, str, Optional[float], Optional[float]]] = []
        for table in POOL_TABLES:
            try:
                rows = conn.execute(
                    f"SELECT ts_code, time, pct_chg, price FROM {table} WHERE trade_date = ?",
                    (self._trade_date,),
                ).fetchall()
            except sqlite3.Error:
                continue
            for code, tick_time, pct_chg, price in rows:
                if code:
                    out.append(
                        (table, str(code), str(tick_time or ""), _num(pct_chg), _num(price))
                    )
        return out

    def _name(self, code: str) -> str:
        if not self._names:
            self._load_names()
        return self._names.get(code, "")

    def _load_names(self) -> None:
        try:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT ts_code, name FROM stock_basic "
                    "WHERE name IS NOT NULL AND name != ''"
                ).fetchall()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning("score audit: 读股票名称失败：%s", exc)
            return
        self._names = {str(code): str(name) for code, name in rows}

    def _write(self, record: Mapping[str, Any]) -> None:
        if self._fh is None:
            return
        payload = dict(record)
        payload.setdefault("logged_at", datetime.now(_TZ).isoformat())
        try:
            self._fh.write(json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n")
        except (TypeError, ValueError) as exc:
            logger.warning("score audit: 序列化失败（跳过一条）：%s", exc)



def _score_of(
    code: str,
    *,
    scores_by_code: Mapping[str, float],
    db_scores: Mapping[str, float],
    last_scores: Mapping[str, float],
) -> Optional[float]:
    for source in (scores_by_code, db_scores, last_scores):
        value = source.get(code)
        if value is not None:
            number = _num(value)
            if number is not None:
                return number
    return None


def _relative_gain_ratio(
    price: Optional[float],
    pre_close: Optional[float],
    upper_limit: Optional[float],
) -> Optional[float]:
    """相对涨幅 = (price - pre_close) / (upper_limit - pre_close)。"""
    if price is None or pre_close is None or upper_limit is None:
        return None
    if price <= 0 or pre_close <= 0 or upper_limit <= pre_close:
        return None
    return (price - pre_close) / (upper_limit - pre_close)
