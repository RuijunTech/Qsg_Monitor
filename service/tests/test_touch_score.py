"""触板按需打分（`app.board.touch_score`）单测。

覆盖产品确认的口径：
- 逐 tick 入口只认「>=09:31 且 price>=upper_limit」，每票每天只尝试第一次；
- 读因子行一次、``ts_event`` 对不上就放弃（不重试）；
- 成功时写内存缓存 + ``model_score_latest``（input_ts=触板 tick 的 epoch 秒）
  + 调一次落表回调；
- 回放切换 ``reset`` 清缓存/latch，并让队列里的旧事件失效。
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.board import touch_score
from app.persistence.schema import init_immutable_db
from app.quote.codes import to_ts_code
from app.runner.factor_snapshot import FactorReading, FactorValue

DATE = "20261208"
TZ = ZoneInfo("Asia/Shanghai")


def _epoch_ns(trade_date: str, hms: str) -> int:
    dt = datetime.strptime(f"{trade_date} {hms}", "%Y%m%d %H:%M:%S").replace(tzinfo=TZ)
    return int(dt.timestamp()) * 1_000_000_000


def _tick(code: str = "000001", time: str = "09:31:05", price: float = 11.0,
          upper: float = 11.0):
    return SimpleNamespace(code=code, time=time, price=price, upper_limit=upper)


class FakeSnapshot:
    def __init__(self, reading: FactorReading) -> None:
        self._reading = reading
        self.closed = False

    def read(self) -> FactorReading:
        return self._reading

    def close(self) -> None:
        self.closed = True


class FakeModel:
    def __init__(self, value: float = 0.9) -> None:
        self.value = value
        self.calls = 0

    def predict(self, rows, trade_date=0):
        self.calls += 1
        return [{"ts_code": row["ts_code"], "seal_prob": self.value} for row in rows]


def _reading(trade_date: str, ts_code: str, hms: str = "09:31:05") -> FactorReading:
    payload = {
        "ts_event": _epoch_ns(trade_date, hms),
        "values": {"amount": 1.0},
    }
    value = FactorValue(signal="limit_up_amount", symbol=ts_code, payload=payload, ver=2, slot=0)
    return FactorReading(
        values={("limit_up_amount", ts_code): value},
        signature=b"sig",
        stable=True,
        slot_count=1,
        slot_size=1,
    )


def _worker(tmp_path, readings: FactorReading | None = None) -> touch_score.TouchScore:
    db = str(tmp_path / "immutable.db")
    init_immutable_db(db)
    worker = touch_score.TouchScore(
        factor_segment=str(tmp_path / "segment"),
        model_dir=str(tmp_path / "model"),
        immutable_db=db,
        model_id="limit_up_v3",
        output_name="seal_prob",
    )
    worker._model = FakeModel()
    if readings is not None:
        worker._snapshot = FakeSnapshot(readings)
    return worker


def _event(code: str, generation: int = 0, hms: str = "09:31:05", tick_ns: int | None = None) -> dict:
    return {
        "trade_date": DATE,
        "ts_code": to_ts_code(code),
        "tick_time": hms,
        "tick_ns": tick_ns if tick_ns is not None else (
            (9 * 3600 + 31 * 60 + 5) * 1_000_000_000
        ),
        "price": 11.0,
        "upper_limit": 11.0,
        "generation": generation,
    }


def _rows(db: str) -> list[tuple]:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        return list(conn.execute(
            "SELECT trade_date, ts_code, model_id, output_name, value, input_ts "
            "FROM model_score_latest"
        ))
    finally:
        conn.close()


# ── 逐 tick 入口 ────────────────────────────────────────────────────────────


def test_emit_tick_requires_limit_up():
    worker = touch_score.TouchScore(
        factor_segment="s", model_dir="m", immutable_db="db",
        model_id="limit_up_v3", output_name="seal_prob",
    )
    worker.emit_tick(_tick(price=10.99, upper=11.0), DATE)
    assert worker._queue.qsize() == 0


def test_emit_tick_requires_intraday_window():
    worker = touch_score.TouchScore(
        factor_segment="s", model_dir="m", immutable_db="db",
        model_id="limit_up_v3", output_name="seal_prob",
    )
    worker.emit_tick(_tick(time="09:30:59"), DATE)
    assert worker._queue.qsize() == 0
    worker.emit_tick(_tick(time="09:31:00"), DATE)
    assert worker._queue.qsize() == 1


def test_emit_tick_only_first_touch():
    worker = touch_score.TouchScore(
        factor_segment="s", model_dir="m", immutable_db="db",
        model_id="limit_up_v3", output_name="seal_prob",
    )
    worker.emit_tick(_tick(), DATE)
    worker.emit_tick(_tick(time="09:31:06"), DATE)
    assert worker._queue.qsize() == 1


# ── worker ─────────────────────────────────────────────────────────────────


def test_process_writes_cache_score_table_and_snapshot(tmp_path):
    ts_code = to_ts_code("000001")
    worker = _worker(tmp_path, _reading(DATE, ts_code))
    calls: list[str] = []
    worker.snapshot_update = calls.append

    assert worker._process(_event("000001")) is True
    # 内存缓存（给写侧分数通道 / 立即落表用）
    assert worker.probs(DATE) == {ts_code: 0.9}
    # 落库：input_ts = 触板 tick 的 epoch 秒（20261208 09:31:05）
    rows = _rows(worker.immutable_db)
    assert len(rows) == 1
    trade_date, code, model_id, output, value, input_ts = rows[0]
    assert (trade_date, code, model_id, output) == (DATE, ts_code, "limit_up_v3", "seal_prob")
    assert abs(value - 0.9) < 1e-9
    assert input_ts == _epoch_ns(DATE, "09:31:05") // 1_000_000_000
    assert calls == [DATE]


def test_process_gives_up_when_factor_ts_mismatch(tmp_path):
    ts_code = to_ts_code("000001")
    # 因子行是 09:40:00，触板 tick 是 09:31:05 → 差 > 5s，放弃
    worker = _worker(tmp_path, _reading(DATE, ts_code, hms="09:40:00"))
    calls: list[str] = []
    worker.snapshot_update = calls.append

    assert worker._process(_event("000001")) is False
    assert worker.probs(DATE) == {}
    assert _rows(worker.immutable_db) == []
    assert calls == []


def test_process_skips_when_score_already_cached(tmp_path):
    ts_code = to_ts_code("000001")
    worker = _worker(tmp_path, _reading(DATE, ts_code))
    worker._scores[(DATE, ts_code, "limit_up_v3", "seal_prob")] = (0.8, 1)

    assert worker._process(_event("000001")) is False
    assert worker._model.calls == 0


# ── 回放切换 ────────────────────────────────────────────────────────────────


def test_reset_clears_scores_and_invalidates_queued_events(tmp_path):
    ts_code = to_ts_code("000001")
    worker = _worker(tmp_path, _reading(DATE, ts_code))
    assert worker._process(_event("000001")) is True
    old_generation = worker._generation

    worker.reset(DATE)

    assert worker.probs(DATE) == {}
    assert (DATE, ts_code) not in worker._attempted
    # 队列里带着旧 generation 的事件不能再被处理
    assert worker._process(_event("000001", generation=old_generation)) is False


def test_feature_ts_ok_tolerance():
    assert touch_score._feature_ts_ok(_epoch_ns(DATE, "09:31:05"), "09:31:05")
    assert touch_score._feature_ts_ok(_epoch_ns(DATE, "09:31:00"), "09:31:05")
    assert not touch_score._feature_ts_ok(_epoch_ns(DATE, "09:30:59"), "09:31:05")
    assert not touch_score._feature_ts_ok(None, "09:31:05")


def test_reset_admitted_removes_memory_and_file(tmp_path, monkeypatch):
    """回放切换清 latch：内存 + board_admitted_<date>.json 都要清。"""
    from app.board import _snapshot_common

    monkeypatch.setenv("IMMUTABLE_DB", str(tmp_path / "immutable.db"))
    _snapshot_common.reset_admitted_cache()
    path = tmp_path / f"board_admitted_{DATE}.json"
    table = "first_board_intraday_snapshot"
    code = to_ts_code("000001")
    path.write_text('{"%s": ["%s"]}' % (table, code), encoding="utf-8")

    assert _snapshot_common.admitted_codes(table, DATE) == frozenset({code})
    _snapshot_common.reset_admitted(DATE)
    assert not path.exists()
    assert _snapshot_common.admitted_codes(table, DATE) == frozenset()
