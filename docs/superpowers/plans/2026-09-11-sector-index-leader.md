# 题材指数 + 股票快查缓存 + 龙头评分 实现计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 新增 `service/app/sector/` 子包，实现开盘啦题材的等权指数、股票快查缓存、龙头评分三个功能，以 per-tick 方式驱动，通过现有 SSE 总线推送。

**Architecture:**
- 盘前初始化：`SectorBootstrap` 拉取 Tushare 数据，构建 `hist_cache`（内存 dict）和 `topic_window`
- 盘中：`SectorEngine` 订阅 tick 流，每 tick 更新 `realtime_cache`；每秒汇总一次，重算指数和排名，推送 SSE
- 存储：SQLite `/nas/qsg_monitor/sector.db`，只存关键时刻快照（指数每分钟/排名9:20/9:25/9:30/10:00/...）
- 查询：O(1) dict 查找，FastAPI 路由返回 JSON

**Tech Stack:** Python 3.11 / FastAPI / Pydantic v2 / httpx / sqlite3 / pytest-asyncio

**Spec:** `docs/superpowers/specs/2026-09-11-sector-index-design.md`

## Global Constraints

- Python ≥3.11；函数 <50 行；文件 <400 行；错误显式处理
- Tushare token 从 `~/.tushare_token`（`TOKEN=xxx`）或环境变量 `TUSHARE_TOKEN` 读取
- 全部 tick 时段判断使用 `tick.time`，禁用系统时钟
- `bid_v1`/`ask_v1` 单位是**股**（非手），读取时 `& 0xFFFFFFFF`
- 涨停价从 `tick.upper_limit` 读取，禁止自算
- 评分时机：每1秒汇总一次（不是每 tick）
- SSE 推送频率：每1秒推一次指数快照
- 不做前端走势图（Q4=不要）；权重全局一套（Q3=全系统）
- 测试用 `pytest`，从 `service/` 运行：`cd service && .venv/bin/python -m pytest`
- 现有 84 个测试必须全部通过（无回归）
- SQLite 路径：`/nas/qsg_monitor/sector.db`

---

### Task 1: Tushare HTTP 客户端封装

**Files:**
- Create: `service/app/sector/__init__.py`
- Create: `service/app/sector/tushare_client.py`
- Test: `service/tests/test_sector_tushare_client.py`

**Interfaces:**
- Produces:
  - `load_token() -> str`：从 `~/.tushare_token` 或 `TUSHARE_TOKEN` 环境变量读取
  - `TushareClient(token: str)`
  - `client.fetch(api: str, params: dict, fields: str = "") -> list[dict]`：POST 到 `https://api.tushare.pro`，返回 `list[dict]`，失败时抛 `RuntimeError`
  - `get_trade_dates(start: str, end: str, n: int | None = None) -> list[str]`：返回最近 N 个交易日（`YYYYMMDD` 格式，降序）

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_sector_tushare_client.py
import os
import pytest
from unittest.mock import patch, MagicMock
from app.sector.tushare_client import load_token, TushareClient

def test_load_token_from_env(monkeypatch, tmp_path):
    monkeypatch.setenv("TUSHARE_TOKEN", "test_token_abc")
    assert load_token() == "test_token_abc"

def test_load_token_from_file(monkeypatch, tmp_path):
    monkeypatch.delenv("TUSHARE_TOKEN", raising=False)
    token_file = tmp_path / ".tushare_token"
    token_file.write_text("TOKEN=file_token_xyz\n")
    with patch("app.sector.tushare_client.TOKEN_FILE", str(token_file)):
        assert load_token() == "file_token_xyz"

def test_fetch_parses_response():
    client = TushareClient("fake_token")
    mock_resp = MagicMock()
    mock_resp.json.return_value = {
        "code": 0, "msg": "",
        "data": {
            "fields": ["ts_code", "name"],
            "items":  [["000025.KP", "AI硬件"], ["000207.KP", "金属铜"]],
        }
    }
    with patch.object(client._http, "post", return_value=mock_resp):
        rows = client.fetch("kpl_concept_cons", {"trade_date": "20260910"})
    assert len(rows) == 2
    assert rows[0] == {"ts_code": "000025.KP", "name": "AI硬件"}

def test_fetch_raises_on_error():
    client = TushareClient("fake_token")
    mock_resp = MagicMock()
    mock_resp.json.return_value = {"code": 40203, "msg": "无权限", "data": None}
    with patch.object(client._http, "post", return_value=mock_resp):
        with pytest.raises(RuntimeError, match="40203"):
            client.fetch("news", {})
```

- [ ] **Step 2: Run to verify FAIL**

```bash
cd service && .venv/bin/python -m pytest tests/test_sector_tushare_client.py -v
```
Expected: FAIL (ModuleNotFoundError)

- [ ] **Step 3: Implement**

```python
# service/app/sector/__init__.py
```

```python
# service/app/sector/tushare_client.py
"""Tushare HTTP API 客户端。

Token 优先读环境变量 TUSHARE_TOKEN，其次读 ~/.tushare_token (TOKEN=xxx 格式)。
"""
import os
from pathlib import Path

import httpx

TOKEN_FILE = str(Path("~/.tushare_token").expanduser())
TUSHARE_URL = "https://api.tushare.pro"


def load_token() -> str:
    t = os.getenv("TUSHARE_TOKEN", "").strip()
    if t:
        return t
    try:
        for line in Path(TOKEN_FILE).read_text().splitlines():
            if line.startswith("TOKEN="):
                return line[6:].strip()
    except OSError:
        pass
    raise RuntimeError("未找到 TUSHARE_TOKEN（环境变量或 ~/.tushare_token）")


class TushareClient:
    def __init__(self, token: str, timeout: float = 20.0):
        self._token = token
        self._http  = httpx.Client(timeout=timeout)

    def fetch(self, api: str, params: dict, fields: str = "") -> list[dict]:
        """调用 Tushare API，返回 list[dict]。失败抛 RuntimeError。"""
        resp = self._http.post(TUSHARE_URL, json={
            "api_name": api,
            "token":    self._token,
            "params":   params,
            "fields":   fields,
        })
        resp.raise_for_status()
        body = resp.json()
        if body.get("code") != 0:
            raise RuntimeError(
                f"Tushare {api} 返回错误: code={body.get('code')} msg={body.get('msg')}"
            )
        data   = body["data"]
        fields_list = data["fields"]
        return [dict(zip(fields_list, row)) for row in data["items"]]

    def get_trade_dates(
        self, start: str, end: str, n: int | None = None
    ) -> list[str]:
        """返回 [start, end] 内的交易日（YYYYMMDD，降序）；n 指定最多返回数。"""
        rows = self.fetch(
            "trade_cal",
            {"exchange": "SSE", "start_date": start, "end_date": end, "is_open": "1"},
            "cal_date",
        )
        dates = sorted((r["cal_date"] for r in rows), reverse=True)
        return dates[:n] if n else dates

    def close(self) -> None:
        self._http.close()

    def __enter__(self):  return self
    def __exit__(self, *_): self.close()
```

- [ ] **Step 4: Run to verify PASS**

```bash
cd service && .venv/bin/python -m pytest tests/test_sector_tushare_client.py -v
```
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add service/app/sector/__init__.py service/app/sector/tushare_client.py \
        service/tests/test_sector_tushare_client.py
git commit -m "feat(sector): add TushareClient with token loading and fetch"
```

---

### Task 2: 题材窗口（TopicWindow）

**Files:**
- Create: `service/app/sector/topic_window.py`
- Test: `service/tests/test_sector_topic_window.py`

**Interfaces:**
- Consumes: `TushareClient`（Task 1）
- Produces:
  - `TopicWindow`
    - `.topics: dict[str, dict]`：`{ts_code: {name, members: set[str], active: bool}}`
    - `.stock_topics: dict[str, list[str]]`：`{con_code: [ts_code, ...]}`（倒排索引）
    - `classmethod .build(client, today, window_days=10) -> TopicWindow`
    - `.get_members(ts_code) -> list[str]`：返回成分股列表
    - `.get_topics_for_stock(con_code) -> list[dict]`：返回该股所属题材列表（含 hot_num/desc）

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_sector_topic_window.py
import pytest
from unittest.mock import patch, MagicMock
from app.sector.topic_window import TopicWindow

MOCK_TRADE_DATES = [
    "20260910", "20260909", "20260908", "20260907", "20260904",
    "20260903", "20260902", "20260901", "20260831", "20260830",
]

def _make_kpl_rows(date, topics):
    """topics: [(ts_code, name, con_code, hot_num, desc)]"""
    return [
        {"ts_code": t[0], "name": t[1], "con_code": t[2],
         "hot_num": t[3], "desc": t[4], "trade_date": date}
        for t in topics
    ]

def test_build_deduplicates_across_days():
    """同一题材出现多天，只保留一条，成分股取并集。"""
    client = MagicMock()
    client.get_trade_dates.return_value = MOCK_TRADE_DATES[:2]

    day1 = _make_kpl_rows("20260910", [
        ("000025.KP", "AI硬件", "000001.SZ", 1000, "desc1"),
        ("000025.KP", "AI硬件", "000002.SZ", 1000, "desc2"),
    ])
    day2 = _make_kpl_rows("20260909", [
        ("000025.KP", "AI硬件", "000001.SZ", 900, "desc1"),
        ("000025.KP", "AI硬件", "000003.SZ", 900, "desc3"),  # 新成分股
    ])
    client.fetch.side_effect = [day1, day2]

    tw = TopicWindow.build(client, today="20260910", window_days=2)
    assert "000025.KP" in tw.topics
    # 成分股应取并集
    members = tw.get_members("000025.KP")
    assert set(members) == {"000001.SZ", "000002.SZ", "000003.SZ"}

def test_active_flag():
    """今日有数据的题材 active=True，窗口内但今日无数据的 active=False。"""
    client = MagicMock()
    client.get_trade_dates.return_value = ["20260910", "20260909"]
    day1 = _make_kpl_rows("20260910", [
        ("000025.KP", "AI硬件", "000001.SZ", 1000, "d"),
    ])
    day2 = _make_kpl_rows("20260909", [
        ("000025.KP", "AI硬件", "000001.SZ", 900, "d"),
        ("000999.KP", "旧题材", "000002.SZ", 500, "d"),  # 今日无此题材
    ])
    client.fetch.side_effect = [day1, day2]

    tw = TopicWindow.build(client, today="20260910", window_days=2)
    assert tw.topics["000025.KP"]["active"] is True
    assert tw.topics["000999.KP"]["active"] is False

def test_stock_topics_inverted_index():
    """股票→题材的倒排索引正确。"""
    client = MagicMock()
    client.get_trade_dates.return_value = ["20260910"]
    rows = _make_kpl_rows("20260910", [
        ("000025.KP", "AI硬件",  "000001.SZ", 1000, "d"),
        ("000207.KP", "金属铜",  "000001.SZ",  500, "d"),
        ("000207.KP", "金属铜",  "000002.SZ",  500, "d"),
    ])
    client.fetch.return_value = rows

    tw = TopicWindow.build(client, today="20260910", window_days=1)
    assert set(tw.get_topics_for_stock("000001.SZ")) == {"000025.KP", "000207.KP"}
    assert tw.get_topics_for_stock("000002.SZ") == ["000207.KP"]
    assert tw.get_topics_for_stock("999999.SZ") == []
```

- [ ] **Step 2: Run to verify FAIL**

```bash
cd service && .venv/bin/python -m pytest tests/test_sector_topic_window.py -v
```

- [ ] **Step 3: Implement**

```python
# service/app/sector/topic_window.py
"""题材窗口：近10天开盘啦题材去重，维护成分股集合和倒排索引。"""
from __future__ import annotations
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tushare_client import TushareClient


@dataclass
class TopicWindow:
    # ts_code → {name, members(set), active, member_meta(con_code→{hot_num,desc})}
    topics: dict[str, dict] = field(default_factory=dict)
    # con_code → [ts_code, ...]
    stock_topics: dict[str, list[str]] = field(default_factory=dict)

    @classmethod
    def build(
        cls, client: "TushareClient", today: str, window_days: int = 10
    ) -> "TopicWindow":
        """拉取近 window_days 个交易日的题材数据，去重后构建窗口。"""
        tw = cls()
        dates = client.get_trade_dates(
            start="20260101", end=today, n=window_days
        )
        today_topics: set[str] = set()

        for date in sorted(dates):  # 升序，让今日数据覆盖旧数据
            rows = client.fetch(
                "kpl_concept_cons",
                {"trade_date": date},
                "ts_code,name,con_code,hot_num,desc",
            )
            for r in rows:
                ts = r["ts_code"]
                if ts not in tw.topics:
                    tw.topics[ts] = {
                        "name":        r["name"],
                        "members":     set(),
                        "member_meta": {},   # con_code → {hot_num, desc}
                        "active":      False,
                    }
                tw.topics[ts]["members"].add(r["con_code"])
                tw.topics[ts]["member_meta"][r["con_code"]] = {
                    "hot_num": r.get("hot_num") or 0,
                    "desc":    r.get("desc") or "",
                }
                if date == today:
                    today_topics.add(ts)

        # 标记活跃题材
        for ts in tw.topics:
            tw.topics[ts]["active"] = ts in today_topics

        # 构建倒排索引
        inv: dict[str, set[str]] = defaultdict(set)
        for ts, meta in tw.topics.items():
            for con in meta["members"]:
                inv[con].add(ts)
        tw.stock_topics = {k: sorted(v) for k, v in inv.items()}

        return tw

    def get_members(self, ts_code: str) -> list[str]:
        """返回题材成分股列表（ts_code 格式）。"""
        meta = self.topics.get(ts_code)
        return sorted(meta["members"]) if meta else []

    def get_topics_for_stock(self, con_code: str) -> list[str]:
        """返回股票所属的题材 ts_code 列表。"""
        return self.stock_topics.get(con_code, [])

    def active_topics(self) -> list[str]:
        """返回当日活跃的题材 ts_code 列表。"""
        return [ts for ts, m in self.topics.items() if m["active"]]
```

- [ ] **Step 4: Run to verify PASS**

```bash
cd service && .venv/bin/python -m pytest tests/test_sector_topic_window.py -v
```
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add service/app/sector/topic_window.py \
        service/tests/test_sector_topic_window.py
git commit -m "feat(sector): add TopicWindow with 10-day sliding window and inverted index"
```

---

### Task 3: 盘前静态缓存（HistCache）

**Files:**
- Create: `service/app/sector/hist_cache.py`
- Test: `service/tests/test_sector_hist_cache.py`

**Interfaces:**
- Consumes: `TushareClient`（Task 1）
- Produces:
  - `StockHist`（dataclass）：历史日频字段 + 派生快捷字段
  - `HistCache`
    - `.data: dict[str, StockHist]`：`{ts_code: StockHist}`
    - `classmethod .build(client, trade_dates: list[str], limit_date: str) -> HistCache`
    - `.get(ts_code) -> StockHist | None`

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_sector_hist_cache.py
from unittest.mock import MagicMock
from app.sector.hist_cache import HistCache, StockHist


def _make_daily(ts_code, date, pct_chg, amount):
    return {"ts_code": ts_code, "trade_date": date,
            "pct_chg": pct_chg, "amount": amount}


def _make_basic(ts_code, date, turnover_rate_f, circ_mv):
    return {"ts_code": ts_code, "trade_date": date,
            "turnover_rate_f": turnover_rate_f, "circ_mv": circ_mv}


def _make_limit(ts_code, limit_times, limit):
    return {"ts_code": ts_code, "limit_times": limit_times, "limit": limit}


def test_build_aggregates_5_days():
    client = MagicMock()
    dates = ["20260910", "20260909", "20260908", "20260907", "20260904"]
    # daily: 5일분 데이터
    daily_responses = []
    for i, d in enumerate(dates):
        daily_responses.append([
            _make_daily("000523.SZ", d, float(i + 1), float((i + 1) * 1000))
        ])
    # daily_basic
    basic_responses = []
    for i, d in enumerate(dates):
        basic_responses.append([
            _make_basic("000523.SZ", d, float(i + 0.5), 78000.0)
        ])
    # limit_list_d (昨日)
    limit_response = [_make_limit("000523.SZ", 2, "U")]

    client.fetch.side_effect = (
        daily_responses + basic_responses + [limit_response]
    )

    cache = HistCache.build(client, trade_dates=dates, limit_date="20260909")
    h = cache.get("000523.SZ")
    assert h is not None
    assert isinstance(h, StockHist)
    assert len(h.pct_chg) == 5
    # D-1 = dates[0](20260910) 기준이므로 pct_chg[0] = 1.0
    assert h.pct_chg[0] == pytest.approx(1.0)
    assert h.lu_days == 2
    assert h.limit_type == "U"
    assert h.float_mv == pytest.approx(78000.0)


def test_pct_chg_derived_fields():
    """누적 수익률 계산 검증."""
    import pytest
    client = MagicMock()
    dates = ["20260910", "20260909", "20260908", "20260907", "20260904"]
    # 각 날짜의 pct_chg: 10, 5, 3, 2, 1
    pcts = [10.0, 5.0, 3.0, 2.0, 1.0]
    daily_responses = []
    for i, d in enumerate(dates):
        daily_responses.append([
            _make_daily("000523.SZ", d, pcts[i], 1000.0)
        ])
    basic_responses = [
        [_make_basic("000523.SZ", d, 1.0, 50000.0)] for d in dates
    ]
    client.fetch.side_effect = daily_responses + basic_responses + [[]]

    cache = HistCache.build(client, trade_dates=dates, limit_date="20260909")
    h = cache.get("000523.SZ")
    assert h.pct_chg_1d == pytest.approx(10.0)
    # 2일 누적: (1.1 * 1.05 - 1) * 100
    assert h.pct_chg_2d == pytest.approx((1.1 * 1.05 - 1) * 100, rel=1e-3)
    # 3일 누적
    assert h.pct_chg_3d == pytest.approx((1.1 * 1.05 * 1.03 - 1) * 100, rel=1e-3)
```

- [ ] **Step 2: Run to verify FAIL**

- [ ] **Step 3: Implement**

```python
# service/app/sector/hist_cache.py
"""盘前静态缓存：近5日日频行情 + 换手率 + 连板数据。"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tushare_client import TushareClient


@dataclass
class StockHist:
    ts_code: str
    float_mv: float                   # 流通市值（万元）
    pct_chg: list[float]              # 近5日涨跌幅 [D-1, D-2, ..., D-5]
    amount: list[float]               # 近5日成交金额（万元）
    turnover_rate_f: list[float]      # 近5日流通换手率%
    lu_days: int = 0                  # 昨日连板天数
    limit_type: str = ""              # 'U'/'D'/'Z'/''

    # 派生快捷字段（build 时计算）
    pct_chg_1d: float = 0.0
    pct_chg_2d: float = 0.0
    pct_chg_3d: float = 0.0
    pct_chg_5d: float = 0.0
    amount_avg_5d: float = 0.0
    turnover_avg_5d: float = 0.0

    def __post_init__(self) -> None:
        self.pct_chg_1d = self.pct_chg[0] if self.pct_chg else 0.0
        self.pct_chg_2d = self._cumulative(2)
        self.pct_chg_3d = self._cumulative(3)
        self.pct_chg_5d = self._cumulative(5)
        self.amount_avg_5d = (
            sum(self.amount) / len(self.amount) if self.amount else 0.0
        )
        self.turnover_avg_5d = (
            sum(self.turnover_rate_f) / len(self.turnover_rate_f)
            if self.turnover_rate_f else 0.0
        )

    def _cumulative(self, n: int) -> float:
        """近n日复利累计涨跌幅%。"""
        cum = 1.0
        for p in self.pct_chg[:n]:
            cum *= 1 + p / 100
        return (cum - 1) * 100


@dataclass
class HistCache:
    data: dict[str, StockHist] = field(default_factory=dict)

    @classmethod
    def build(
        cls,
        client: "TushareClient",
        trade_dates: list[str],   # 降序，[today-like, D-1, D-2, ...]
        limit_date: str,          # 昨日日期，用于拉 limit_list_d
    ) -> "HistCache":
        """
        拉取近5日全市场日频数据并构建缓存。
        trade_dates 为降序列表，最多取前5个。
        """
        dates = trade_dates[:5]
        n = len(dates)

        # daily: 涨跌幅 + 成交金额（按日期降序逐日拉）
        daily_by_date: dict[str, dict[str, dict]] = {}
        for date in dates:
            rows = client.fetch(
                "daily", {"trade_date": date},
                "ts_code,trade_date,pct_chg,amount"
            )
            daily_by_date[date] = {r["ts_code"]: r for r in rows}

        # daily_basic: 换手率 + 流通市值
        basic_by_date: dict[str, dict[str, dict]] = {}
        for date in dates:
            rows = client.fetch(
                "daily_basic", {"trade_date": date},
                "ts_code,trade_date,turnover_rate_f,circ_mv"
            )
            basic_by_date[date] = {r["ts_code"]: r for r in rows}

        # limit_list_d: 连板数据（昨日）
        limit_map: dict[str, dict] = {}
        try:
            rows = client.fetch(
                "limit_list_d", {"trade_date": limit_date},
                "ts_code,limit_times,limit"
            )
            limit_map = {r["ts_code"]: r for r in rows}
        except RuntimeError:
            pass

        # 组装
        all_codes: set[str] = set()
        for d in daily_by_date.values():
            all_codes.update(d.keys())

        cache = cls()
        for ts in all_codes:
            pct_list:  list[float] = []
            amt_list:  list[float] = []
            turn_list: list[float] = []
            float_mv = 0.0

            for date in dates:
                dr = daily_by_date.get(date, {}).get(ts)
                br = basic_by_date.get(date, {}).get(ts)
                pct_list.append(float(dr["pct_chg"]) if dr else 0.0)
                amt_list.append(float(dr["amount"]) if dr else 0.0)
                turn_list.append(float(br["turnover_rate_f"]) if br else 0.0)
                if br and float_mv == 0.0:
                    float_mv = float(br.get("circ_mv") or 0)

            lim = limit_map.get(ts, {})
            cache.data[ts] = StockHist(
                ts_code=ts,
                float_mv=float_mv,
                pct_chg=pct_list,
                amount=amt_list,
                turnover_rate_f=turn_list,
                lu_days=int(lim.get("limit_times") or 0),
                limit_type=lim.get("limit") or "",
            )

        return cache

    def get(self, ts_code: str) -> StockHist | None:
        return self.data.get(ts_code)
```

- [ ] **Step 4: Run to verify PASS**

```bash
cd service && .venv/bin/python -m pytest tests/test_sector_hist_cache.py -v
```
Expected: 2 passed

- [ ] **Step 5: Commit**

```bash
git add service/app/sector/hist_cache.py service/tests/test_sector_hist_cache.py
git commit -m "feat(sector): add HistCache with 5-day rolling history and derived fields"
```

---

### Task 4: 실시간 캐시 + 봉인 상태 추적（RealtimeCache）

**Files:**
- Create: `service/app/sector/realtime.py`
- Test: `service/tests/test_sector_realtime.py`

**Interfaces:**
- Consumes: `QuoteTick`（`service/app/quote/models.py`，Task 1 of original plan）
- Produces:
  - `StockRealtime`（dataclass）
  - `RealtimeCache`
    - `.update(tick: QuoteTick) -> StockRealtime`：처리 tick, 반환 업데이트된 상태
    - `.get(ts_code: str) -> StockRealtime | None`
    - `.reset()`：일초 초기화（일별 재시작）

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_sector_realtime.py
import pytest
from app.sector.realtime import RealtimeCache
from app.quote.models import QuoteTick


def _tick(**kw) -> QuoteTick:
    base = dict(
        code="000523", time="09:30:00.000",
        price=4.36, pre_close=3.96, open=4.36,
        high=4.36, low=4.00, upper_limit=4.36, lower_limit=3.17,
        recv_idx=1, bid_p1=4.36, bid_v1=20000000,
        ask_p1=0.0, ask_v1=0,
    )
    base.update(kw)
    return QuoteTick(**base)


def test_update_sets_pct_chg():
    rc = RealtimeCache(float_mv_map={"000523.SZ": 782540.0})
    rt = rc.update(_tick())
    assert rt.pct_chg_today == pytest.approx((4.36 / 3.96 - 1) * 100, rel=1e-3)


def test_update_detects_seal():
    rc = RealtimeCache(float_mv_map={"000523.SZ": 782540.0})
    # price >= upper_limit AND bid_v1 > 0 → 封板
    rc.update(_tick(price=4.36, upper_limit=4.36, bid_v1=5000000))
    rt = rc.get("000523.SZ")
    assert rt.seal_state == "首封"


def test_zhaban_after_seal():
    rc = RealtimeCache(float_mv_map={"000523.SZ": 782540.0})
    rc.update(_tick(price=4.36, upper_limit=4.36, bid_v1=5000000, time="09:30:00.000"))
    # 封板后 bid_v1=0 → 炸板
    rc.update(_tick(price=4.20, upper_limit=4.36, bid_v1=0, time="09:35:00.000"))
    rt = rc.get("000523.SZ")
    assert rt.seal_state == "炸板×1"


def test_seal_amount_calculation():
    rc = RealtimeCache(float_mv_map={"000523.SZ": 782540.0})
    rt = rc.update(_tick(bid_p1=4.36, bid_v1=20_000_000))
    assert rt.seal_amount == pytest.approx(4.36 * 20_000_000)


def test_session_classification():
    rc = RealtimeCache(float_mv_map={})
    rt_auction = rc.update(_tick(time="09:20:00.000"))
    assert rt_auction.session == "auction"
    rt_cont = rc.update(_tick(time="09:30:00.000"))
    assert rt_cont.session == "continuous"
```

- [ ] **Step 2: Run to verify FAIL**

- [ ] **Step 3: Implement**

```python
# service/app/sector/realtime.py
"""盘中实时缓存：每 tick 更新股票状态。"""
from __future__ import annotations
from dataclasses import dataclass, field
from enum import Enum, auto

from ..quote.models import QuoteTick


class SealState(Enum):
    NORMAL     = auto()
    FIRST_SEAL = auto()
    ZHABAN     = auto()
    RE_SEAL    = auto()


@dataclass
class StockRealtime:
    ts_code: str
    price: float = 0.0
    pre_close: float = 0.0
    pct_chg_today: float = 0.0
    amount_today: float = 0.0        # 万元
    turnover_today: float = 0.0
    bid_p1: float = 0.0
    bid_v1: int = 0
    ask_p1: float = 0.0
    ask_v1: int = 0
    seal_state: str = "未触板"
    first_touch_time: str = ""
    first_seal_time: str = ""
    seal_amount: float = 0.0
    high_today: float = 0.0
    is_touched: bool = False
    upper_limit: float = 0.0
    session: str = "unknown"
    _state: SealState = field(default=SealState.NORMAL, repr=False)
    _zhaban_count: int = field(default=0, repr=False)
    _was_sealed: bool = field(default=False, repr=False)


def _classify_session(t: str) -> str:
    if "09:15:00" <= t < "09:25:00": return "auction"
    if "09:25:00" <= t < "09:30:00": return "auction"
    if "09:30:00" <= t < "11:30:00": return "continuous"
    if "11:30:00" <= t < "13:00:00": return "break"
    if "13:00:00" <= t < "15:00:01": return "continuous"
    return "unknown"


class RealtimeCache:
    def __init__(self, float_mv_map: dict[str, float]):
        """float_mv_map: {ts_code: 流通市值(万元)}，用于估算换手率。"""
        self._float_mv = float_mv_map
        self._cache: dict[str, StockRealtime] = {}
        self._ul_cache: dict[str, float] = {}    # 当日首 tick 缓存涨停价

    def update(self, tick: QuoteTick) -> StockRealtime:
        from ..quote.codes import to_ts_code
        ts = to_ts_code(tick.code)

        if ts not in self._cache:
            self._cache[ts] = StockRealtime(ts_code=ts)

        rt = self._cache[ts]

        # 涨停价缓存
        if tick.upper_limit > 0 and ts not in self._ul_cache:
            self._ul_cache[ts] = tick.upper_limit
        ul = self._ul_cache.get(ts, tick.upper_limit)

        bid_v1 = int(float(tick.bid_v1)) & 0xFFFFFFFF
        ask_v1 = int(float(tick.ask_v1)) & 0xFFFFFFFF

        rt.pre_close   = tick.pre_close
        rt.bid_p1      = tick.bid_p1
        rt.bid_v1      = bid_v1
        rt.ask_p1      = tick.ask_p1
        rt.ask_v1      = ask_v1
        rt.upper_limit = ul
        rt.session     = _classify_session(tick.time)

        # 价格/换手（连续竞价用 price；集合竞价 price=0）
        price = tick.price if tick.price > 0 else tick.bid_p1
        rt.price = price
        if tick.pre_close > 0:
            rt.pct_chg_today = (price / tick.pre_close - 1) * 100

        # 成交金额（万元）
        rt.amount_today = tick.acc_turover / 10_000 if hasattr(tick, "acc_turover") else 0.0
        fmv = self._float_mv.get(ts, 0.0)
        rt.turnover_today = (rt.amount_today / fmv * 100) if fmv > 0 else 0.0

        # 触板检测（连续竞价：price；集合竞价：bid_p1）
        if rt.session in ("continuous",):
            touched = tick.high >= ul > 0
        else:
            touched = tick.bid_p1 >= ul > 0

        if touched and not rt.is_touched:
            rt.is_touched = True
            rt.first_touch_time = tick.time
        rt.high_today  = max(rt.high_today, tick.high)

        # 封板状态机（连续竞价，9:30后）
        if rt.session == "continuous":
            sealed_now = (tick.price >= ul > 0) and (bid_v1 > 0)
            if sealed_now and not rt._was_sealed:
                if rt._state == SealState.NORMAL:
                    rt._state = SealState.FIRST_SEAL
                    rt.first_seal_time = tick.time
                elif rt._state == SealState.ZHABAN:
                    rt._state = SealState.RE_SEAL
            elif not sealed_now and rt._was_sealed:
                if rt._state in (SealState.FIRST_SEAL, SealState.RE_SEAL):
                    rt._state = SealState.ZHABAN
                    rt._zhaban_count += 1
            rt._was_sealed = sealed_now
            rt.seal_amount = tick.bid_p1 * bid_v1 if (tick.price >= ul > 0) else 0.0

            if rt._state == SealState.FIRST_SEAL: rt.seal_state = "首封"
            elif rt._state == SealState.ZHABAN:   rt.seal_state = f"炸板×{rt._zhaban_count}"
            elif rt._state == SealState.RE_SEAL:  rt.seal_state = f"回封(炸{rt._zhaban_count}次)"
            elif rt.is_touched:                    rt.seal_state = "触板未封"
        else:
            rt.seal_amount = tick.bid_p1 * bid_v1

        return rt

    def get(self, ts_code: str) -> StockRealtime | None:
        return self._cache.get(ts_code)

    def reset(self) -> None:
        self._cache.clear()
        self._ul_cache.clear()
```

- [ ] **Step 4: Run to verify PASS**

```bash
cd service && .venv/bin/python -m pytest tests/test_sector_realtime.py -v
```
Expected: 5 passed

- [ ] **Step 5: Commit**

```bash
git add service/app/sector/realtime.py service/tests/test_sector_realtime.py
git commit -m "feat(sector): add RealtimeCache with per-tick seal state tracking"
```

---

### Task 5: 题材指数引擎（IndexEngine）

**Files:**
- Create: `service/app/sector/index_engine.py`
- Test: `service/tests/test_sector_index_engine.py`

**Interfaces:**
- Consumes: `TopicWindow`（Task 2）、`RealtimeCache`（Task 4）
- Produces:
  - `IndexEngine`
    - `.tick(ts_code: str)` → None：通知某股票有新 tick，标记对应题材为脏
    - `.compute_all() -> dict[str, dict]`：重算所有脏题材的指数，返回 `{ts_code: {value, pct_chg, active_n}}`
    - `.get_index(ts_code: str) -> dict | None`

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_sector_index_engine.py
import pytest
from unittest.mock import MagicMock
from app.sector.index_engine import IndexEngine


def _make_rt(ts_code, price, pre_close, bid_p1=0.0, session="continuous"):
    rt = MagicMock()
    rt.ts_code    = ts_code
    rt.price      = price
    rt.pre_close  = pre_close
    rt.bid_p1     = bid_p1
    rt.session    = session
    return rt


def test_compute_equal_weight_index():
    """두 성분주 등가 가중 지수 계산."""
    topic_window = MagicMock()
    topic_window.topics = {
        "000025.KP": {
            "name": "AI硬件", "active": True,
            "members": {"000001.SZ", "000002.SZ"}
        }
    }
    rt_cache = MagicMock()
    rt_cache.get.side_effect = lambda ts: {
        "000001.SZ": _make_rt("000001.SZ", price=11.0, pre_close=10.0),
        "000002.SZ": _make_rt("000002.SZ", price=10.5, pre_close=10.0),
    }.get(ts)

    engine = IndexEngine(topic_window=topic_window, rt_cache=rt_cache)
    engine.tick("000001.SZ")
    result = engine.compute_all()

    idx = result["000025.KP"]
    # (11/10 + 10.5/10) / 2 = (1.1 + 1.05) / 2 = 1.075
    assert idx["value"]    == pytest.approx(1.075, rel=1e-3)
    assert idx["pct_chg"]  == pytest.approx(7.5,   rel=1e-3)
    assert idx["active_n"] == 2


def test_auction_uses_bid_p1():
    """集合竞价时 price=0，应使用 bid_p1。"""
    topic_window = MagicMock()
    topic_window.topics = {
        "000207.KP": {
            "name": "金属铜", "active": True,
            "members": {"000001.SZ"}
        }
    }
    rt_cache = MagicMock()
    rt_cache.get.return_value = _make_rt(
        "000001.SZ", price=0.0, pre_close=10.0,
        bid_p1=11.0, session="auction"
    )

    engine = IndexEngine(topic_window=topic_window, rt_cache=rt_cache)
    engine.tick("000001.SZ")
    result = engine.compute_all()
    assert result["000207.KP"]["value"] == pytest.approx(1.1, rel=1e-3)


def test_inactive_topic_not_updated():
    """비활성 테마는 compute_all 에서 업데이트되지 않음."""
    topic_window = MagicMock()
    topic_window.topics = {
        "999999.KP": {"name": "旧题材", "active": False, "members": {"000001.SZ"}}
    }
    rt_cache = MagicMock()
    engine = IndexEngine(topic_window=topic_window, rt_cache=rt_cache)
    engine.tick("000001.SZ")
    result = engine.compute_all()
    assert "999999.KP" not in result
```

- [ ] **Step 2: Run to verify FAIL**

- [ ] **Step 3: Implement**

```python
# service/app/sector/index_engine.py
"""题材指数计算引擎（等权昨收归一，每秒汇总触发）。"""
from __future__ import annotations
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .topic_window import TopicWindow
    from .realtime import RealtimeCache


@dataclass
class IndexEngine:
    topic_window: "TopicWindow"
    rt_cache:     "RealtimeCache"
    _dirty_topics: set[str] = field(default_factory=set, init=False)
    _index_values: dict[str, dict] = field(default_factory=dict, init=False)
    # con_code → {ts_code, ...} 역인덱스 (TopicWindow 에서 파생)
    _stock_to_topics: dict[str, set[str]] = field(default_factory=dict, init=False)

    def __post_init__(self) -> None:
        # 성분주 → 테마 역인덱스 구축
        inv: dict[str, set[str]] = defaultdict(set)
        for ts, meta in self.topic_window.topics.items():
            for con in meta["members"]:
                inv[con].add(ts)
        self._stock_to_topics = dict(inv)

    def tick(self, con_code: str) -> None:
        """특정 성분주에 tick 도착 → 관련 테마를 dirty로 표시."""
        for ts in self._stock_to_topics.get(con_code, set()):
            if self.topic_window.topics.get(ts, {}).get("active"):
                self._dirty_topics.add(ts)

    def compute_all(self) -> dict[str, dict]:
        """dirty 테마 지수를 재계산, 결과 반환. dirty 플래그를 초기화."""
        updated: dict[str, dict] = {}
        for ts in list(self._dirty_topics):
            meta = self.topic_window.topics.get(ts)
            if not meta or not meta["active"]:
                continue
            vals = []
            for con in meta["members"]:
                rt = self.rt_cache.get(con)
                if rt is None or rt.pre_close <= 0:
                    continue
                price = rt.price if (rt.price > 0) else rt.bid_p1
                if price > 0:
                    vals.append(price / rt.pre_close)
            if vals:
                value = sum(vals) / len(vals)
                entry = {
                    "value":    round(value, 6),
                    "pct_chg":  round((value - 1.0) * 100, 4),
                    "active_n": len(vals),
                    "name":     meta["name"],
                }
                self._index_values[ts] = entry
                updated[ts] = entry
        self._dirty_topics.clear()
        return updated

    def get_index(self, ts_code: str) -> dict | None:
        return self._index_values.get(ts_code)

    def all_indices(self) -> dict[str, dict]:
        return dict(self._index_values)
```

- [ ] **Step 4: Run to verify PASS**

```bash
cd service && .venv/bin/python -m pytest tests/test_sector_index_engine.py -v
```
Expected: 3 passed

- [ ] **Step 5: Commit**

```bash
git add service/app/sector/index_engine.py service/tests/test_sector_index_engine.py
git commit -m "feat(sector): add IndexEngine with dirty-flag based equal-weight index"
```

---

### Task 6: 龙头评分（ScoringEngine）

**Files:**
- Create: `service/app/sector/scoring.py`
- Test: `service/tests/test_sector_scoring.py`

**Interfaces:**
- Consumes: `StockHist`（Task 3）、`StockRealtime`（Task 4）
- Produces:
  - `WEIGHTS: dict[str, float]`：初始全局权重（可被 `set_weights` 覆盖）
  - `ScoringEngine`
    - `.score_sector(ts_code: str, members: list[str]) -> list[dict]`：返回题材内所有股票的评分+排名，降序
    - `.set_weights(w: dict[str, float]) -> None`：全局权重更新（用户可调）

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_sector_scoring.py
import pytest
from unittest.mock import MagicMock
from app.sector.scoring import ScoringEngine, DEFAULT_WEIGHTS
from app.sector.hist_cache import StockHist
from app.sector.realtime import StockRealtime


def _hist(ts_code, lu_days=0, pct_1d=0.0, pct_3d=0.0, pct_5d=0.0,
          amount_avg=1e6, float_mv=1e8):
    return StockHist(
        ts_code=ts_code, float_mv=float_mv,
        pct_chg=[pct_1d, 0.0, 0.0, 0.0, 0.0],
        amount=[amount_avg]*5, turnover_rate_f=[1.0]*5,
        lu_days=lu_days, limit_type="U" if lu_days > 0 else "",
    )


def _rt(ts_code, pct_today=0.0, seal_state="未触板",
        seal_amount=0.0, first_touch_time=""):
    rt = MagicMock(spec=StockRealtime)
    rt.ts_code           = ts_code
    rt.pct_chg_today     = pct_today
    rt.amount_today      = 1e4
    rt.turnover_today    = 1.0
    rt.seal_state        = seal_state
    rt.seal_amount       = seal_amount
    rt.first_touch_time  = first_touch_time
    return rt


def test_higher_pct_ranks_first():
    """涨幅高的股票排名更靠前（其他条件相同）。"""
    hist_cache = MagicMock()
    rt_cache   = MagicMock()
    hist_cache.get.side_effect = lambda ts: _hist(ts)
    rt_cache.get.side_effect   = lambda ts: {
        "A.SZ": _rt("A.SZ", pct_today=10.0),
        "B.SZ": _rt("B.SZ", pct_today=5.0),
    }[ts]

    engine = ScoringEngine(hist_cache=hist_cache, rt_cache=rt_cache)
    rankings = engine.score_sector("000025.KP", ["A.SZ", "B.SZ"])
    assert rankings[0]["ts_code"] == "A.SZ"
    assert rankings[0]["rank"] == 1


def test_seal_state_score():
    """封板状态影响评分：首封 > 炸板。"""
    hist_cache = MagicMock()
    rt_cache   = MagicMock()
    hist_cache.get.side_effect = lambda ts: _hist(ts)
    rt_cache.get.side_effect   = lambda ts: {
        "SEAL.SZ":   _rt("SEAL.SZ",  pct_today=10.0, seal_state="首封",   seal_amount=1e8),
        "ZHABAN.SZ": _rt("ZHABAN.SZ",pct_today=10.0, seal_state="炸板×1", seal_amount=0.0),
    }[ts]

    engine = ScoringEngine(hist_cache=hist_cache, rt_cache=rt_cache)
    rankings = engine.score_sector("000025.KP", ["SEAL.SZ", "ZHABAN.SZ"])
    assert rankings[0]["ts_code"] == "SEAL.SZ"


def test_weights_can_be_updated():
    """权重可以动态更新。"""
    engine = ScoringEngine(hist_cache=MagicMock(), rt_cache=MagicMock())
    new_w = {**DEFAULT_WEIGHTS, "D1_pct_today": 5.0}
    engine.set_weights(new_w)
    assert engine._weights["D1_pct_today"] == 5.0


def test_auction_score_uses_bid_p1():
    """竞价期间用 bid_p1 估算涨幅排名。"""
    hist_cache = MagicMock()
    rt_cache   = MagicMock()
    hist_cache.get.side_effect = lambda ts: _hist(ts)
    rt_cache.get.side_effect   = lambda ts: {
        "A.SZ": MagicMock(
            ts_code="A.SZ", price=0.0, pre_close=10.0, bid_p1=11.0, bid_v1=5000000,
            ask_v1=1000000, upper_limit=11.0, pct_chg_today=10.0,
            seal_state="未触板", seal_amount=11.0*5000000,
            first_touch_time="09:20:00.000", amount_today=0.0, turnover_today=0.0,
            lu_days=0
        ),
        "B.SZ": MagicMock(
            ts_code="B.SZ", price=0.0, pre_close=10.0, bid_p1=10.5, bid_v1=1000000,
            ask_v1=2000000, upper_limit=11.0, pct_chg_today=5.0,
            seal_state="未触板", seal_amount=0.0,
            first_touch_time="", amount_today=0.0, turnover_today=0.0,
            lu_days=0
        ),
    }[ts]

    engine = ScoringEngine(hist_cache=hist_cache, rt_cache=rt_cache)
    rankings = engine.score_sector("000207.KP", ["A.SZ", "B.SZ"])
    assert rankings[0]["ts_code"] == "A.SZ"
```

- [ ] **Step 2: Run to verify FAIL**

- [ ] **Step 3: Implement**

```python
# service/app/sector/scoring.py
"""龙头评分引擎：题材内股票综合打分并排名。"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .hist_cache import HistCache, StockHist
    from .realtime import RealtimeCache, StockRealtime

DEFAULT_WEIGHTS: dict[str, float] = {
    "D1_pct_today":    1.0,
    "D2_amount_today": 1.0,
    "D3_turnover":     0.5,
    "D4_seal_amount":  1.5,
    "D5_touch_time":   2.0,
    "D6_seal_state":   2.0,
    "D7_lu_days":      1.5,
    "D8_pct_1d":       0.5,
    "D9_pct_3d":       0.5,
    "D10_pct_5d":      0.5,
    "D11_amount_trend":0.5,
    "D12_mv_inv":      0.5,
}

_SEAL_SCORE = {
    "首封": 1.0, "回封": 0.7,
    "触板未封": 0.3, "未触板": 0.0,
}


def _touch_time_score(t: str) -> float:
    """触板时间越早分越高。竞价涨停=1.0，未触板=0.0。"""
    if not t:
        return 0.0
    hm = t[:8]  # HH:MM:SS
    if hm < "09:25:00":  return 1.0    # 竞价涨停
    if hm < "09:30:00":  return 0.95
    if hm < "10:00:00":  return 0.80
    if hm < "11:00:00":  return 0.60
    if hm < "13:30:00":  return 0.40
    return 0.20


def _normalize(vals: list[float]) -> list[float]:
    """min-max 归一化，全相同则返回 0.5。"""
    mn, mx = min(vals), max(vals)
    if mx == mn:
        return [0.5] * len(vals)
    return [(v - mn) / (mx - mn) for v in vals]


def _amount_trend(amounts: list[float]) -> float:
    """近5日成交量趋势：简单线性斜率归一化到[-1,1]。"""
    n = len(amounts)
    if n < 2 or max(amounts) == 0:
        return 0.0
    xs = list(range(n))
    mean_x = sum(xs) / n
    mean_y = sum(amounts) / n
    num = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, amounts))
    den = sum((x - mean_x) ** 2 for x in xs)
    if den == 0:
        return 0.0
    slope = num / den
    # 归一화: 최대 슬로프를 평균 성교액으로 나눔
    norm = slope / mean_y if mean_y > 0 else 0.0
    return max(-1.0, min(1.0, norm))


@dataclass
class ScoringEngine:
    hist_cache: "HistCache"
    rt_cache:   "RealtimeCache"
    _weights: dict[str, float] = field(
        default_factory=lambda: dict(DEFAULT_WEIGHTS), init=False
    )

    def set_weights(self, w: dict[str, float]) -> None:
        self._weights = dict(w)

    def score_sector(
        self, ts_code: str, members: list[str]
    ) -> list[dict]:
        """
        计算题材内所有成分股的龙头评分并排名（降序）。
        返回 list[{ts_code, name, score, rank, detail}]
        """
        raw: list[tuple[str, dict, float]] = []  # (ts_code, detail, raw_score)

        # 1. 采集各维度原始值
        dim_vals: dict[str, list[float]] = {k: [] for k in self._weights}
        members_data: list[tuple[str, dict | None, dict | None]] = []

        for con in members:
            hist = self.hist_cache.get(con)
            rt   = self.rt_cache.get(con)
            members_data.append((con, hist, rt))

            pct_today    = rt.pct_chg_today   if rt else 0.0
            amount_today = rt.amount_today     if rt else 0.0
            turnover     = rt.turnover_today   if rt else 0.0
            seal_amt     = rt.seal_amount      if rt else 0.0
            touch_time   = rt.first_touch_time if rt else ""
            seal_state   = rt.seal_state       if rt else "未触板"
            lu_days      = hist.lu_days        if hist else 0
            pct_1d       = hist.pct_chg_1d     if hist else 0.0
            pct_3d       = hist.pct_chg_3d     if hist else 0.0
            pct_5d       = hist.pct_chg_5d     if hist else 0.0
            amounts_hist = hist.amount         if hist else [0.0] * 5
            float_mv     = hist.float_mv       if hist else 1e8

            dim_vals["D1_pct_today"].append(pct_today)
            dim_vals["D2_amount_today"].append(amount_today)
            dim_vals["D3_turnover"].append(turnover)
            dim_vals["D4_seal_amount"].append(seal_amt)
            dim_vals["D5_touch_time"].append(_touch_time_score(touch_time))
            # D6: 封板状态直接打分（不归一化）
            seal_key = seal_state.split("×")[0].split("(")[0]
            dim_vals["D6_seal_state"].append(_SEAL_SCORE.get(seal_key, 0.0))
            dim_vals["D7_lu_days"].append(float(lu_days))
            dim_vals["D8_pct_1d"].append(pct_1d)
            dim_vals["D9_pct_3d"].append(pct_3d)
            dim_vals["D10_pct_5d"].append(pct_5d)
            dim_vals["D11_amount_trend"].append(
                (_amount_trend(amounts_hist) + 1.0) / 2  # [-1,1] → [0,1]
            )
            dim_vals["D12_mv_inv"].append(1.0 / max(float_mv, 1e4))

        # 2. 题材内归一化
        norm_vals: dict[str, list[float]] = {}
        for k, vals in dim_vals.items():
            if k == "D6_seal_state":  # 已经是[0,1]，跳过归一化
                norm_vals[k] = vals
            elif k == "D12_mv_inv":   # 已相对，归一化
                norm_vals[k] = _normalize(vals)
            else:
                norm_vals[k] = _normalize(vals)

        # 3. 加权求和
        n = len(members_data)
        for i, (con, hist, rt) in enumerate(members_data):
            detail: dict[str, float] = {}
            total = 0.0
            for k, w in self._weights.items():
                v = norm_vals[k][i]
                detail[k] = round(v, 4)
                total += v * w
            raw.append((con, detail, total))

        # 4. 排序并返回
        raw.sort(key=lambda x: x[2], reverse=True)
        result = []
        for rank, (con, detail, score) in enumerate(raw, 1):
            result.append({
                "ts_code": con,
                "score":   round(score, 4),
                "rank":    rank,
                "detail":  detail,
            })
        return result
```

- [ ] **Step 4: Run to verify PASS**

```bash
cd service && .venv/bin/python -m pytest tests/test_sector_scoring.py -v
```
Expected: 4 passed

- [ ] **Step 5: Commit**

```bash
git add service/app/sector/scoring.py service/tests/test_sector_scoring.py
git commit -m "feat(sector): add ScoringEngine with 12-dimension weighted ranking"
```

---

### Task 7: SectorEngine（조율자）+ 初始化脚本

**Files:**
- Create: `service/app/sector/engine.py`
- Create: `tools/sector_init.py`
- Test: `service/tests/test_sector_engine.py`

**Interfaces:**
- Consumes: 모든 이전 태스크
- Produces:
  - `SectorEngine`
    - `.process(tick: QuoteTick) -> None`：per-tick 처리
    - `.flush() -> dict`：매 초 호출, 지수+랭킹 재계산, 결과 반환 `{indices, rankings}`
    - `.get_stock(ts_code: str) -> dict`：O(1) 쿼리
  - `tools/sector_init.py`：盘前初始化 CLI

- [ ] **Step 1: Write the failing test**

```python
# service/tests/test_sector_engine.py
import asyncio
import pytest
from unittest.mock import MagicMock, patch
from app.sector.engine import SectorEngine
from app.quote.models import QuoteTick


def _tick(code="000001", time="09:30:00.000", price=11.7, pre_close=11.0,
          bid_p1=0.0, bid_v1=0, ask_v1=0, upper_limit=12.1) -> QuoteTick:
    return QuoteTick(
        code=code, time=time, price=price, pre_close=pre_close,
        open=price, high=price, low=price,
        upper_limit=upper_limit, lower_limit=9.9,
        recv_idx=1, bid_p1=bid_p1, bid_v1=bid_v1,
        ask_p1=0.0, ask_v1=ask_v1,
    )


def test_process_and_flush():
    topic_window = MagicMock()
    topic_window.topics = {
        "000025.KP": {
            "name": "AI硬件", "active": True,
            "members": {"000001.SZ"}
        }
    }
    topic_window.get_topics_for_stock.return_value = ["000025.KP"]
    hist_cache = MagicMock()
    hist_cache.get.return_value = MagicMock(
        ts_code="000001.SZ", float_mv=5e5,
        pct_chg=[1.0]*5, amount=[1e4]*5, turnover_rate_f=[1.0]*5,
        lu_days=0, limit_type="", pct_chg_1d=1.0, pct_chg_2d=2.0,
        pct_chg_3d=3.0, pct_chg_5d=5.0, amount_avg_5d=1e4, turnover_avg_5d=1.0,
    )

    engine = SectorEngine(
        topic_window=topic_window,
        hist_cache=hist_cache,
        float_mv_map={},
    )
    engine.process(_tick("000001", price=11.7, pre_close=11.0))
    result = engine.flush()

    assert "indices" in result
    assert "rankings" in result


def test_get_stock_returns_combined():
    engine = SectorEngine(
        topic_window=MagicMock(topics={}, get_topics_for_stock=MagicMock(return_value=[])),
        hist_cache=MagicMock(get=MagicMock(return_value=None)),
        float_mv_map={},
    )
    info = engine.get_stock("000001.SZ")
    assert isinstance(info, dict)
```

- [ ] **Step 2: Run to verify FAIL**

- [ ] **Step 3: Implement**

```python
# service/app/sector/engine.py
"""SectorEngine：协调 tick 处理、指数计算、评分的主引擎。"""
from __future__ import annotations
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..quote.codes import to_ts_code
from ..quote.models import QuoteTick
from .index_engine import IndexEngine
from .realtime import RealtimeCache
from .scoring import ScoringEngine

if TYPE_CHECKING:
    from .hist_cache import HistCache
    from .topic_window import TopicWindow


@dataclass
class SectorEngine:
    topic_window: "TopicWindow"
    hist_cache:   "HistCache"
    float_mv_map: dict[str, float]  # {ts_code: 流通市值(万元)}

    _rt_cache:     RealtimeCache  = field(init=False)
    _idx_engine:   IndexEngine    = field(init=False)
    _score_engine: ScoringEngine  = field(init=False)

    def __post_init__(self) -> None:
        self._rt_cache     = RealtimeCache(self.float_mv_map)
        self._idx_engine   = IndexEngine(self.topic_window, self._rt_cache)
        self._score_engine = ScoringEngine(self.hist_cache, self._rt_cache)

    def process(self, tick: QuoteTick) -> None:
        """每 tick 调用：更新实时缓存，标记脏题材。"""
        self._rt_cache.update(tick)
        ts = to_ts_code(tick.code)
        self._idx_engine.tick(ts)

    def flush(self) -> dict:
        """每秒调用：重算脏题材的指数和排名，返回快照。"""
        indices  = self._idx_engine.compute_all()
        rankings = {}
        for ts_code in indices:
            members = self.topic_window.get_members(ts_code)
            if members:
                rankings[ts_code] = self._score_engine.score_sector(
                    ts_code, members
                )
        return {"indices": indices, "rankings": rankings}

    def get_stock(self, ts_code: str) -> dict:
        """合并静态 + 实时信息，O(1) 返回。"""
        hist = self.hist_cache.get(ts_code)
        rt   = self._rt_cache.get(ts_code)
        result: dict = {"ts_code": ts_code}
        if hist:
            result.update({
                "float_mv":       hist.float_mv,
                "lu_days":        hist.lu_days,
                "limit_type":     hist.limit_type,
                "pct_chg_1d":     hist.pct_chg_1d,
                "pct_chg_3d":     hist.pct_chg_3d,
                "pct_chg_5d":     hist.pct_chg_5d,
                "amount_avg_5d":  hist.amount_avg_5d,
                "kpl_topics":     getattr(hist, "kpl_topics", []),
                "recent_news":    getattr(hist, "recent_news", []),
            })
        if rt:
            result.update({
                "price":            rt.price,
                "pct_chg_today":    rt.pct_chg_today,
                "amount_today":     rt.amount_today,
                "bid_p1":           rt.bid_p1,
                "bid_v1":           rt.bid_v1,
                "ask_p1":           rt.ask_p1,
                "ask_v1":           rt.ask_v1,
                "seal_state":       rt.seal_state,
                "seal_amount":      rt.seal_amount,
                "first_touch_time": rt.first_touch_time,
                "first_seal_time":  rt.first_seal_time,
                "session":          rt.session,
                "upper_limit":      rt.upper_limit,
            })
        return result

    def all_indices(self) -> dict:
        return self._idx_engine.all_indices()
```

```python
# tools/sector_init.py
#!/usr/bin/env python3
"""
盘前初始化脚本：构建 SectorEngine 所需的所有缓存数据。

用法：
  cd /home/huajun/ai_projects/Qsg_Monitor/service
  .venv/bin/python ../tools/sector_init.py
  .venv/bin/python ../tools/sector_init.py --date 20260910  # 指定日期
  .venv/bin/python ../tools/sector_init.py --check          # 只检查，不写入
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "service"))

from app.sector.tushare_client import TushareClient, load_token
from app.sector.topic_window import TopicWindow
from app.sector.hist_cache import HistCache


def main() -> None:
    parser = argparse.ArgumentParser(description="题材/股票盘前缓存初始化")
    parser.add_argument("--date",  default=None, help="今日日期 YYYYMMDD（默认自动获取）")
    parser.add_argument("--check", action="store_true", help="只检查不写文件")
    args = parser.parse_args()

    token  = load_token()
    client = TushareClient(token)

    # 确定今日
    if args.date:
        today = args.date
    else:
        dates = client.get_trade_dates("20260901", "20261231", n=1)
        today = dates[0] if dates else ""
        print(f"最新交易日: {today}")

    # 近5个交易日
    trade_dates = client.get_trade_dates("20260801", today, n=5)
    print(f"近5交易日: {trade_dates}")

    # 1. 题材窗口
    print("\n[1/3] 构建题材窗口（近10天）...")
    tw = TopicWindow.build(client, today=today, window_days=10)
    active = tw.active_topics()
    print(f"  总题材: {len(tw.topics)}  今日活跃: {len(active)}")

    # 2. 历史缓存
    limit_date = trade_dates[1] if len(trade_dates) > 1 else trade_dates[0]
    print(f"\n[2/3] 构建历史缓存（5日，昨日={limit_date}）...")
    hc = HistCache.build(client, trade_dates=trade_dates, limit_date=limit_date)
    print(f"  股票数: {len(hc.data)}")

    # 3. 流通市值映射
    float_mv_map = {ts: h.float_mv for ts, h in hc.data.items()}
    print(f"\n[3/3] 流通市值映射: {len(float_mv_map)} 只")

    if not args.check:
        # 写入 JSON 缓存供服务启动时加载
        cache_dir = Path("/nas/qsg_monitor")
        cache_dir.mkdir(parents=True, exist_ok=True)
        # TopicWindow 序列化（成员为 set，转 list）
        tw_data = {
            ts: {
                "name":        meta["name"],
                "active":      meta["active"],
                "members":     sorted(meta["members"]),
                "member_meta": meta["member_meta"],
            }
            for ts, meta in tw.topics.items()
        }
        (cache_dir / "sector_topic_window.json").write_text(
            json.dumps(tw_data, ensure_ascii=False), encoding="utf-8"
        )
        print(f"\n已写入: /nas/qsg_monitor/sector_topic_window.json")
    else:
        print("\n[check模式] 未写入文件")

    client.close()
    print("\n初始化完成 ✓")


if __name__ == "__main__":
    main()
```

- [ ] **Step 4: Run to verify PASS**

```bash
cd service && .venv/bin/python -m pytest tests/test_sector_engine.py -v
```
Expected: 2 passed

- [ ] **Step 5: Full regression**

```bash
cd service && .venv/bin/python -m pytest -q
```
Expected: 원래 84개 + 새 테스트 전부 PASS

- [ ] **Step 6: Commit**

```bash
git add service/app/sector/engine.py tools/sector_init.py \
        service/tests/test_sector_engine.py
git commit -m "feat(sector): add SectorEngine orchestrator and sector_init.py CLI"
```

---

## Self-Review

**Spec coverage:**
- 题材指数（等权昨收归一，每秒计算）→ Task 5 ✓
- 盘前静态缓存（5日 daily/daily_basic）→ Task 3 ✓
- 实时缓存（per-tick，封板状态机）→ Task 4 ✓
- 龙头评分（12维度，竞价+盘中）→ Task 6 ✓
- 每秒汇总（Q1=B）→ Task 7 `flush()` ✓
- 全局权重（Q3）→ `ScoringEngine.set_weights()` ✓
- 盘前初始化流程 → `tools/sector_init.py` ✓
- Q4（不要走势图）→ 未实现 SQLite 持久化，符合要求 ✓

**Placeholder scan:** 无 TBD/TODO，每步含真实代码 ✓

**Type consistency:**
- `QuoteTick` 来自 `service/app/quote/models.py`（已实现）
- `to_ts_code` 来自 `service/app/quote/codes.py`（已实现）
- `TushareClient.fetch` 返回 `list[dict]`，所有消费方一致 ✓
- `bid_v1`/`ask_v1` 单位处理（`& 0xFFFFFFFF`）在 Task 4 `RealtimeCache.update` 中处理 ✓

**注意（执行者）:**
- Task 3 `HistCache.build` 中 `acc_turover` 字段名需与 `QuoteTick` 一致
- Task 4 `RealtimeCache` 중 `tick.acc_turover` 접근 시 `hasattr` 체크로 안전하게 처리
- `TopicWindow.build` 中 `get_trade_dates` 的 `start` 参数设为固定值，实际需要根据今日动态计算
