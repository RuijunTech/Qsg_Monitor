"""board 页排除名单：北交所 / ST / 退市整理（按交易日作用域，纯内存）。

口径见 ``docs/design/board/board-contract.md`` §7：

- **北交所**：``.BJ`` 后缀（``is_bj``）。
- **ST**：名称中带 ``ST``（不区分大小写，涵盖 ``ST`` / ``*ST`` / ``SST`` / ``S*ST`` /
  ``XD*ST`` 等带前缀修饰的写法）。
- **退市整理**：名称 ``^退市`` 或 ``退$``（退市整理期仍可交易，但 Tushare
  ``stock_st`` 不返回，必须单独判据）。

名单按 ``trade_date`` 作用域：只有与当前已注入日期一致时才生效（回放历史日
不会套用今天的名单）。取数与刷新见 :mod:`app.board.exclusion_refresh`。
"""
from __future__ import annotations

import re
import threading
from datetime import datetime
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

# 名称中带 ST 即判 ST（2026-12-10 由「前缀匹配」改为「包含匹配」：
# 除 ST/*ST/SST/S*ST 外，还覆盖 XD/XR/DR 等除权除息前缀修饰的 ST 名称）。
ST_NAME_RE = re.compile(r"ST", re.IGNORECASE)
_TZ = ZoneInfo("Asia/Shanghai")

_lock = threading.Lock()
_date = ""
_st: frozenset[str] = frozenset()
_delisting: frozenset[str] = frozenset()
_source = ""
_fetched_at = ""
_version = 0


def normalize_name(name: object) -> str:
    """名称归一：全角 ``＊`` → ``*``、去首尾空白。"""
    return str(name or "").replace("＊", "*").strip()


def classify_name(name: object) -> str | None:
    """按名称判定排除原因：``"st"`` / ``"delisting"`` / ``None``。"""
    text = normalize_name(name)
    if not text:
        return None
    if ST_NAME_RE.search(text):
        return "st"
    if text.startswith("退市") or text.endswith("退"):
        return "delisting"
    return None


def derive_exclusions(names: Mapping[str, str]) -> tuple[frozenset[str], frozenset[str]]:
    """``{ts_code: name}`` → ``(ST 集合, 退市整理集合)``。"""
    st: set[str] = set()
    delisting: set[str] = set()
    for code, name in names.items():
        if not code:
            continue
        kind = classify_name(name)
        if kind == "st":
            st.add(str(code))
        elif kind == "delisting":
            delisting.add(str(code))
    return frozenset(st), frozenset(delisting)


def is_bj(symbol: str) -> bool:
    """北交所标的（ts_code 后缀 ``.BJ``）。board 页不展示北交所，统一用此判据剔除。"""
    return symbol.endswith(".BJ")


def set_exclusions(
    trade_date: str,
    st_codes: Iterable[str] = (),
    delisting_codes: Iterable[str] = (),
    source: str = "",
) -> dict:
    """整份替换该交易日的排除名单（内存）。

    调用方负责「不要用空名单覆盖已有名单」（见 ``exclusion_refresh._apply``）。
    """
    global _date, _st, _delisting, _source, _fetched_at, _version
    with _lock:
        _date = str(trade_date or "")
        _st = frozenset(str(c) for c in st_codes if c)
        _delisting = frozenset(str(c) for c in delisting_codes if c)
        _source = str(source or "")
        _fetched_at = datetime.now(_TZ).isoformat(timespec="seconds")
        _version += 1
    return snapshot()


def set_st_codes(trade_date: str, codes: Iterable[str]) -> None:
    """兼容旧接口：只设置 ST 名单（清空退市整理集合）。"""
    set_exclusions(trade_date, codes, ())


def exclusion_sets(trade_date: str) -> tuple[frozenset[str], frozenset[str]]:
    """该交易日的 ``(ST 集合, 退市整理集合)``；日期不匹配返回两个空集合。"""
    with _lock:
        if trade_date != _date:
            return frozenset(), frozenset()
        return _st, _delisting


def st_codes(trade_date: str) -> frozenset[str]:
    """该交易日的 ST 名单；日期不匹配（如回放历史日）返回空集合。"""
    return exclusion_sets(trade_date)[0]


def delisting_codes(trade_date: str) -> frozenset[str]:
    """该交易日的退市整理名单；日期不匹配返回空集合。"""
    return exclusion_sets(trade_date)[1]


def is_excluded(
    ts_code: str,
    trade_date: str,
    st: frozenset[str] | None = None,
    delisting: frozenset[str] | None = None,
) -> bool:
    """board 页不展示的标的：北交所 / ST / 退市整理（该交易日名单）。"""
    if is_bj(ts_code):
        return True
    if st is None or delisting is None:
        cur_st, cur_delisting = exclusion_sets(trade_date)
        st = cur_st if st is None else st
        delisting = cur_delisting if delisting is None else delisting
    return ts_code in st or ts_code in delisting


def version() -> int:
    """名单版本号；任何一次整份替换都会 +1（供掩码缓存做 key）。"""
    with _lock:
        return _version


def current_date() -> str:
    """当前已注入名单的交易日（空 = 未注入）。"""
    with _lock:
        return _date


def snapshot() -> dict:
    """当前名单快照（日志 / 健康检查用）。"""
    with _lock:
        return {
            "trade_date": _date,
            "st_count": len(_st),
            "delisting_count": len(_delisting),
            "excluded_count": len(_st) + len(_delisting),
            "source": _source,
            "fetched_at": _fetched_at,
            "version": _version,
        }
