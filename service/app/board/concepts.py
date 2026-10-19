"""概念兜底：KPL / events / 手工补录都没有时，用同花顺板块补位。

看板与 /market 列表的概念列以 KPL 热点题材为主；KPL 只覆盖热点题材，
大量非热点标的没有任何题材（2026-10 全市场约 770 只）。这里用 tushare_db
本地 API 的 ``ths_member`` + ``ths_index`` 做最后一级兜底：

- 优先概念板块（``type=N``），没有再取行业板块（``type=I``）；
- 过滤指数成分、资金/风格标签等泛化板块，避免 "融资融券" 占据概念位；
- 同花顺板块代码越大越新，按代码降序取前 3，优先展示较新的细分概念；
- 按股票缓存，进程内只查一次；本地 API 不可用时静默返回空，不影响看板。

数据源说明见 ``docs/research/sector-data-source-summary.md``。
"""
from __future__ import annotations

import logging
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from typing import Iterable

from ..market.tushare_local import query_local

logger = logging.getLogger(__name__)

_CONCEPT_TYPE = "N"
_INDUSTRY_TYPE = "I"

#: 资金/风格/指数类标签：语义上不是题材，不占概念位。
_GENERIC_NAMES = frozenset({
    "融资融券", "沪股通", "深股通", "港股通", "北向资金", "陆股通",
    "机构重仓", "QFII重仓", "社保重仓", "证金持股", "汇金持股",
    "基金重仓", "信托重仓", "保险重仓", "券商重仓",
    "富时罗素", "标准普尔", "MSCI中国",
    "上证380成份股", "上证180成份股", "上证50样本股", "沪深300样本股",
    "中证500成份股", "创业板综", "深证成指",
    "专精特新", "小盘股", "中盘股", "大盘股", "微盘股", "微盘精选",
    "小盘成长", "中盘价值", "低市净率", "破净股", "破增发价股", "高股息精选",
    "转债标的", "昨日涨停", "昨日连板", "昨日高振幅", "昨日触板",
    "参股保险", "参股银行", "参股券商", "参股期货", "参股新三板",
    "央国企改革", "央企国企改革", "国企改革",
})

#: 财报/指数类板块：如 "2026中报预增"、"XX成份股"。
_GENERIC_PATTERN = re.compile(r"(成份股|样本股|^昨日|^\d{4}.*(预增|预减|扭亏|中报|季报))")

_DAY_LOCK = threading.Lock()
_CACHE_DAY: str | None = None

_INDEX_LOCK = threading.Lock()
_INDEX_MAP: dict[str, tuple[str, str]] | None = None

_TOPIC_LOCK = threading.Lock()
_TOPIC_CACHE: dict[str, list[str]] = {}
_API_FAILED = False


def _today_key() -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d")


def _is_generic(name: str) -> bool:
    return name in _GENERIC_NAMES or bool(_GENERIC_PATTERN.search(name))


def _load_index_map() -> dict[str, tuple[str, str]]:
    """``ts_code -> (板块名, type)``；只保留概念/行业，按日缓存。"""
    global _INDEX_MAP
    day = _today_key()
    with _INDEX_LOCK:
        if _INDEX_MAP is not None and _CACHE_DAY == day:
            return _INDEX_MAP
        mapping: dict[str, tuple[str, str]] = {}
        for typ in (_CONCEPT_TYPE, _INDUSTRY_TYPE):
            try:
                rows = query_local("ths_index", {"type": typ}, timeout=3.0) or []
            except Exception as exc:  # noqa: BLE001 - 兜底失败不能影响看板
                logger.warning("concept fallback: 读取 ths_index(%s) 失败: %s", typ, exc)
                continue
            for row in rows:
                if row.get("end_date"):
                    continue
                code = str(row.get("ts_code") or "")
                name = str(row.get("name") or "").strip()
                if code and name:
                    mapping[code] = (name, typ)
        if mapping:
            _INDEX_MAP = mapping
        return mapping


def _fetch_one(ts_code: str, index_map: dict[str, tuple[str, str]]) -> list[str]:
    global _API_FAILED
    try:
        members = query_local("ths_member", {"con_code": ts_code}, timeout=3.0) or []
    except Exception as exc:  # noqa: BLE001
        if not _API_FAILED:
            _API_FAILED = True
            logger.warning("concept fallback: 读取 ths_member(%s) 失败，概念兜底暂停: %s", ts_code, exc)
        return []

    concepts: list[tuple[str, str]] = []
    industries: list[tuple[str, str]] = []
    for member in members:
        if member.get("end_date"):
            continue
        code = str(member.get("ts_code") or "")
        item = index_map.get(code)
        if item is None:
            continue
        name, typ = item
        if _is_generic(name):
            continue
        (concepts if typ == _CONCEPT_TYPE else industries).append((code, name))

    # 同花顺板块代码越大 = 越新；优先展示较新的细分概念。
    concepts.sort(key=lambda x: x[0], reverse=True)
    industries.sort(key=lambda x: x[0], reverse=True)
    names = list(dict.fromkeys(name for _, name in concepts))[:12]
    if not names and industries:
        names = [industries[0][1]]  # 没有概念时用行业兜底，仍好过空
    return names


def load_fallback_topics(ts_codes: Iterable[str]) -> dict[str, list[str]]:
    """按股票返回同花顺兜底概念候选（最多 12 个）；只返回非空项。

    调用方按 ``events.reason`` 重排后取前 3（见 ``sources.rank_topics_by_reason``）。
    """
    if os.getenv("BOARD_TOPIC_FALLBACK", "1") == "0":
        return {}
    codes = [code for code in dict.fromkeys(ts_codes) if code]
    if not codes:
        return {}

    day = _today_key()
    with _DAY_LOCK:
        global _CACHE_DAY
        if _CACHE_DAY != day:
            _CACHE_DAY = day
            _TOPIC_CACHE.clear()
            _INDEX_MAP = None
        missing = [code for code in codes if code not in _TOPIC_CACHE]

    if missing:
        index_map = _load_index_map()
        if not index_map:
            return {}
        workers = min(8, len(missing))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(lambda code: _fetch_one(code, index_map), missing))
        with _TOPIC_LOCK:
            for code, topics in zip(missing, results):
                _TOPIC_CACHE[code] = topics

    with _TOPIC_LOCK:
        return {code: _TOPIC_CACHE[code] for code in codes if _TOPIC_CACHE.get(code)}
