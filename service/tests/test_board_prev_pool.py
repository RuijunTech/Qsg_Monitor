"""昨日池今日（`tables[].prev_pool`）：live 计算/落库、历史读取、kline 回退。"""

from __future__ import annotations

import asyncio
import sqlite3
from types import SimpleNamespace

import pytest

from app.board import _snapshot_common, prev_pool
from app.persistence.schema import init_immutable_db

D = "20261119"
D1 = "20261118"
TABLE = "first_board_auction"
DB_TABLE = f"{TABLE}_snapshot"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    prev_pool.clear_cache()
    # 默认不走 Tushare daily（离线）；daily 用例自己覆盖
    monkeypatch.setattr(prev_pool, "_daily_map", lambda date: {})
    yield
    prev_pool.clear_cache()


def _db(monkeypatch, tmp_path) -> str:
    path = str(tmp_path / "immutable.db")
    init_immutable_db(path)
    monkeypatch.setenv("IMMUTABLE_DB", path)
    return path


def _seed_pool(path: str, codes: list[str], *, close=None, price=None, updated=None):
    conn = sqlite3.connect(path)
    for code in codes:
        conn.execute(
            f'INSERT INTO "{DB_TABLE}" '
            '(trade_date, ts_code, time, pct_chg, amount, price, auction_pct, '
            ' auction_amount, "close", next_day_price, next_day_updated_at) '
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                D1,
                code,
                "10:00:00",
                0.0,
                0.0,
                10.0,
                None,
                None,
                (close or {}).get(code),
                (price or {}).get(code),
                (updated or {}).get(code),
            ),
        )
    conn.commit()
    conn.close()


def _seed_kline(path: str, trade_date: str, rows: list[tuple[str, str, float]]):
    conn = sqlite3.connect(path)
    conn.executemany(
        "INSERT INTO kline_bar "
        "(trade_date, ts_code, timeframe, bar_time, open, high, low, close, volume) "
        "VALUES (?,?,'1min',?,0,0,0,?,0)",
        [(trade_date, code, bar_time, close) for code, bar_time, close in rows],
    )
    conn.commit()
    conn.close()


class _Cache:
    def __init__(self, snaps: dict, latest: str):
        self._snaps = snaps
        self.latest_tick_time = latest
        self.resets = 0

    def get(self, code):
        return self._snaps.get(code)

    def reset(self):
        self.resets += 1
        self._snaps = {}
        self.latest_tick_time = ""


def _snap(pre_close: float, price: float, time: str = "09:30:00") -> SimpleNamespace:
    return SimpleNamespace(pre_close=pre_close, price=price, time=time)


def _patch_live(monkeypatch, cache):
    from app.market import state as market_state

    monkeypatch.setattr(prev_pool, "_is_live", lambda date: True)
    monkeypatch.setattr(prev_pool, "_today", lambda: D)
    monkeypatch.setattr(prev_pool, "prev_trade_date", lambda date: D1)
    monkeypatch.setattr(market_state, "tick_cache", cache)


def _patch_replay(monkeypatch, cache):
    """回放会话：会话日=回放日，tick_cache 即回放时钟。"""
    from app.market import state as market_state

    monkeypatch.setattr(prev_pool, "_is_replay", lambda: True)
    monkeypatch.setattr(prev_pool, "_replay_date", lambda: D)
    monkeypatch.setattr(prev_pool, "prev_trade_date", lambda date: D1)
    monkeypatch.setattr(market_state, "tick_cache", cache)


def test_live_computes_mean_and_persists(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_pool(path, ["600000.SH", "600001.SH", "600002.SH"])
    cache = _Cache(
        {
            "600000.SH": _snap(10.0, 11.0),
            "600001.SH": _snap(10.0, 9.5),
            # 600002.SH 无 tick → 剔除
        },
        latest="09:30:00",
    )
    _patch_live(monkeypatch, cache)

    result = prev_pool.metrics(D, TABLE)

    assert result == {
        "avg_pct": 2.5,
        "updated_at": "2026-11-19 09:30:00",
        "source": "live",
    }
    conn = sqlite3.connect(path)
    rows = {
        code: (close, price, updated)
        for code, close, price, updated in conn.execute(
            f'SELECT ts_code, "close", next_day_price, next_day_updated_at '
            f'FROM "{DB_TABLE}" WHERE trade_date = ?',
            (D1,),
        )
    }
    conn.close()
    assert rows["600000.SH"] == (10.0, 11.0, "2026-11-19 09:30:00")
    assert rows["600001.SH"] == (10.0, 9.5, "2026-11-19 09:30:00")
    assert rows["600002.SH"] == (None, None, None)


def test_live_before_0925_returns_none(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_pool(path, ["600000.SH"])
    cache = _Cache({"600000.SH": _snap(10.0, 11.0, time="09:24:00")}, latest="09:24:00")
    _patch_live(monkeypatch, cache)

    assert prev_pool.metrics(D, TABLE) is None
    conn = sqlite3.connect(path)
    assert conn.execute(
        f'SELECT COUNT(*) FROM "{DB_TABLE}" WHERE next_day_price IS NOT NULL'
    ).fetchone()[0] == 0
    conn.close()


def test_live_date_guard_resets_cache(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_pool(path, ["600000.SH"])
    cache = _Cache({"600000.SH": _snap(10.0, 11.0)}, latest="09:30:00")
    _patch_live(monkeypatch, cache)
    prev_pool._last_live_date = "20261118"  # 模拟跨日

    assert prev_pool.metrics(D, TABLE) is None
    assert cache.resets == 1


def test_replay_writes_close_and_price(monkeypatch, tmp_path):
    """回放与 live 同口径：09:15 写 close、09:25 起写 next_day_price，落到 D-1 行。"""
    path = _db(monkeypatch, tmp_path)
    _seed_pool(path, ["600000.SH", "600001.SH", "600002.SH"])
    cache = _Cache(
        {
            "600000.SH": _snap(10.0, 11.0, time="10:30:00"),
            "600001.SH": _snap(10.0, 9.5, time="10:30:00"),
            # 600002.SH 无 tick → 剔除
        },
        latest="10:30:00",
    )
    _patch_replay(monkeypatch, cache)

    result = prev_pool.metrics(D, TABLE)

    assert result == {
        "avg_pct": 2.5,
        "updated_at": "2026-11-19 10:30:00",
        "source": "live",
    }
    conn = sqlite3.connect(path)
    rows = {
        code: (close, price, updated)
        for code, close, price, updated in conn.execute(
            f'SELECT ts_code, "close", next_day_price, next_day_updated_at '
            f'FROM "{DB_TABLE}" WHERE trade_date = ?',
            (D1,),
        )
    }
    conn.close()
    assert rows["600000.SH"] == (10.0, 11.0, "2026-11-19 10:30:00")
    assert rows["600001.SH"] == (10.0, 9.5, "2026-11-19 10:30:00")
    assert rows["600002.SH"] == (None, None, None)


def test_replay_before_0915_writes_nothing(monkeypatch, tmp_path):
    """回放 09:15 前不落库（与 live 一致，避免把竞价前的价格当收盘价）。"""
    path = _db(monkeypatch, tmp_path)
    _seed_pool(path, ["600000.SH"])
    cache = _Cache({"600000.SH": _snap(10.0, 11.0, time="09:10:00")}, latest="09:10:00")
    _patch_replay(monkeypatch, cache)

    assert prev_pool.metrics(D, TABLE) is None
    conn = sqlite3.connect(path)
    assert conn.execute(
        f'SELECT COUNT(*) FROM "{DB_TABLE}" '
        'WHERE next_day_price IS NOT NULL OR "close" IS NOT NULL'
    ).fetchone()[0] == 0
    conn.close()


def test_replay_date_switch_clears_caches(monkeypatch, tmp_path):
    """回放日切换时清掉池子/落库节流缓存，避免把上一天的价格写错表。"""
    path = _db(monkeypatch, tmp_path)
    _seed_pool(path, ["600000.SH"])
    cache = _Cache({"600000.SH": _snap(10.0, 11.0, time="10:30:00")}, latest="10:30:00")
    _patch_replay(monkeypatch, cache)
    prev_pool._last_replay_date = "20261118"  # 模拟上一个回放日
    prev_pool._last_persist[(TABLE, D1)] = "10:30"  # 上一回放已写过 10:30
    prev_pool._pool_cache[(TABLE, D1)] = ("600000.SH",)

    assert prev_pool.metrics(D, TABLE)["avg_pct"] == 10.0
    assert prev_pool._last_persist == {(TABLE, D1): "10:30"}  # 删掉旧节流后重新写入
    conn = sqlite3.connect(path)
    assert conn.execute(
        f'SELECT COUNT(*) FROM "{DB_TABLE}" WHERE next_day_price IS NOT NULL'
    ).fetchone()[0] == 1
    conn.close()


def test_historical_reads_stored_values(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_pool(
        path,
        ["600000.SH", "600001.SH"],
        close={"600000.SH": 10.0, "600001.SH": 10.0},
        price={"600000.SH": 11.0, "600001.SH": 9.5},
        updated={"600000.SH": "2026-11-19 10:00:00", "600001.SH": "2026-11-19 10:01:00"},
    )
    monkeypatch.setattr(prev_pool, "_is_live", lambda date: False)
    monkeypatch.setattr(prev_pool, "prev_trade_date", lambda date: D1)

    result = prev_pool.metrics(D, TABLE)
    assert result == {
        "avg_pct": 2.5,
        "updated_at": "2026-11-19 10:01:00",
        "source": "stored",
    }


def test_partial_stored_rows_below_coverage_use_kline(monkeypatch, tmp_path):
    """库存值覆盖率低于阈值（残缺样本，如 12/88）→ 不拿它算均值，整表交给 kline。"""
    path = _db(monkeypatch, tmp_path)
    _seed_pool(
        path,
        ["600000.SH", "600001.SH"],
        close={"600000.SH": 10.0, "600001.SH": 10.0},
        price={"600000.SH": 11.0},  # 只有一行有库存 → 覆盖率 0.5
    )
    _seed_kline(path, D1, [("600000.SH", "14:59:00", 10.0), ("600001.SH", "14:59:00", 10.0)])
    _seed_kline(path, D, [("600000.SH", "14:59:00", 12.0), ("600001.SH", "14:59:00", 12.0)])
    monkeypatch.setattr(prev_pool, "_is_live", lambda date: False)
    monkeypatch.setattr(prev_pool, "prev_trade_date", lambda date: D1)
    monkeypatch.setattr(prev_pool, "_fallback_enabled", lambda: True)

    result = prev_pool.metrics(D, TABLE)
    assert result["source"] == "kline"
    assert result["avg_pct"] == 20.0  # 两只都是 10 -> 12


def test_stored_rows_at_coverage_threshold_use_stored(monkeypatch, tmp_path):
    """覆盖率恰好达阈值（4/5）→ 用库存值，缺行剔除。"""
    path = _db(monkeypatch, tmp_path)
    codes = [f"60000{i}.SH" for i in range(5)]
    _seed_pool(
        path,
        codes,
        close={code: 10.0 for code in codes},
        price={code: 11.0 for code in codes[:4]},
        updated={code: D + " 15:00:00" for code in codes[:4]},
    )
    monkeypatch.setattr(prev_pool, "_is_live", lambda date: False)
    monkeypatch.setattr(prev_pool, "prev_trade_date", lambda date: D1)

    result = prev_pool.metrics(D, TABLE)
    assert result["source"] == "stored"
    assert result["avg_pct"] == 10.0


def test_session_without_ticks_falls_back_to_stored(monkeypatch, tmp_path):
    """会话日但 tick 口径没有样本（盘后重启/当天启动较晚）→ 回落已落库值，而不是 "-"。"""
    path = _db(monkeypatch, tmp_path)
    _seed_pool(
        path,
        ["600000.SH", "600001.SH"],
        close={"600000.SH": 10.0, "600001.SH": 10.0},
        price={"600000.SH": 11.0, "600001.SH": 9.5},
        updated={"600000.SH": D + " 14:59:00", "600001.SH": D + " 14:59:00"},
    )
    empty = _Cache({}, latest="")  # 重启后 tick_cache 为空
    _patch_live(monkeypatch, empty)

    result = prev_pool.metrics(D, TABLE)
    assert result == {
        "avg_pct": 2.5,
        "updated_at": D + " 14:59:00",
        "source": "stored",
    }


def test_replay_before_0925_does_not_fall_back_to_stored(monkeypatch, tmp_path):
    """回放 09:25 前仍显示 "-"：不能把上一轮回放留下的库存值提前当成今日收益。"""
    path = _db(monkeypatch, tmp_path)
    _seed_pool(
        path,
        ["600000.SH"],
        close={"600000.SH": 10.0},
        price={"600000.SH": 11.0},
        updated={"600000.SH": D + " 15:00:00"},
    )
    cache = _Cache({"600000.SH": _snap(10.0, 11.0, time="09:10:00")}, latest="09:10:00")
    _patch_replay(monkeypatch, cache)

    assert prev_pool.metrics(D, TABLE) is None


def test_kline_fallback_when_no_stored_values(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_pool(path, ["600000.SH", "600001.SH"])
    _seed_kline(path, D1, [("600000.SH", "14:59:00", 10.0), ("600001.SH", "14:59:00", 10.0)])
    _seed_kline(path, D, [("600000.SH", "14:59:00", 11.0), ("600001.SH", "15:00:00", 9.5)])
    monkeypatch.setattr(prev_pool, "_is_live", lambda date: False)
    monkeypatch.setattr(prev_pool, "prev_trade_date", lambda date: D1)
    monkeypatch.setattr(prev_pool, "_fallback_enabled", lambda: True)

    result = prev_pool.metrics(D, TABLE)
    assert result == {
        "avg_pct": 2.5,
        "updated_at": "2026-11-19 15:00:00",
        "source": "kline",
    }


def test_kline_fallback_can_be_disabled(monkeypatch, tmp_path):
    path = _db(monkeypatch, tmp_path)
    _seed_pool(path, ["600000.SH"])
    _seed_kline(path, D1, [("600000.SH", "14:59:00", 10.0)])
    _seed_kline(path, D, [("600000.SH", "14:59:00", 11.0)])
    monkeypatch.setattr(prev_pool, "_is_live", lambda date: False)
    monkeypatch.setattr(prev_pool, "prev_trade_date", lambda date: D1)
    monkeypatch.setattr(prev_pool, "_fallback_enabled", lambda: False)

    assert prev_pool.metrics(D, TABLE) is None


def test_empty_pool_returns_none(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    monkeypatch.setattr(prev_pool, "_is_live", lambda date: False)
    monkeypatch.setattr(prev_pool, "prev_trade_date", lambda date: D1)
    assert prev_pool.metrics(D, TABLE) is None


def test_envelope_attaches_prev_pool(monkeypatch, tmp_path):
    _db(monkeypatch, tmp_path)
    monkeypatch.setattr(
        prev_pool, "metrics", lambda date, table_id: {"avg_pct": 1.25, "updated_at": "x", "source": "live"}
    )
    payload = _snapshot_common.envelope(D, {TABLE: []})
    tables = {
        table["id"]: table
        for group in payload["groups"]
        for table in group["tables"]
    }
    assert tables[TABLE]["prev_pool"]["avg_pct"] == 1.25
    assert "prev_pool" not in tables.get("user_strategy", {})


def test_watch_forever_populates_live_cache(monkeypatch, tmp_path):
    """后台任务独立于 SSE 订阅者，负责把 live 值算出来并落库。"""
    path = _db(monkeypatch, tmp_path)
    _seed_pool(path, ["600000.SH"])
    cache = _Cache({"600000.SH": _snap(10.0, 11.0)}, latest="09:30:00")
    _patch_live(monkeypatch, cache)
    monkeypatch.setattr(prev_pool, "LIVE_INTERVAL_S", 0.01)

    async def run():
        task = asyncio.create_task(prev_pool.watch_forever())
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
    assert prev_pool._live_latest[(D, TABLE)]["avg_pct"] == 10.0
    assert prev_pool.metrics(D, TABLE)["source"] == "live"


def test_daily_fallback_prefers_pre_close(monkeypatch, tmp_path):
    """无库存值时，daily 回退用 Tushare 的 close/pre_close（与 live 同口径）。"""
    path = _db(monkeypatch, tmp_path)
    _seed_pool(path, ["600000.SH", "600001.SH"])
    monkeypatch.setattr(prev_pool, "_is_live", lambda date: False)
    monkeypatch.setattr(prev_pool, "prev_trade_date", lambda date: D1)
    monkeypatch.setattr(
        prev_pool,
        "_daily_map",
        lambda date: {"600000.SH": (11.0, 10.0), "600001.SH": (9.5, 10.0)},
    )
    result = prev_pool._daily_metrics(D, TABLE, D1)
    assert result == {
        "avg_pct": 2.5,
        "updated_at": "2026-11-19 15:00:00",
        "source": "daily",
    }
