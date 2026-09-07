"""Tushare 打板专题数据源适配器（接入 vendored tushare_db）。

tushare_db 使用顶层模块导入（config / database / models / downloaders），
故通过把 vendor 目录注入 sys.path 后按顶层模块导入。
"""

import sys
from pathlib import Path

VENDOR_DIR = Path(__file__).resolve().parents[2] / "vendor" / "tushare_db"


def _ensure_vendor_on_path() -> None:
    p = str(VENDOR_DIR)
    if p not in sys.path:
        sys.path.insert(0, p)


def list_apis() -> list[str]:
    """返回已注册的 22 个 Tushare 打板专题接口名。"""
    _ensure_vendor_on_path()
    from downloaders.registry import DOWNLOADERS  # noqa: PLC0415

    return sorted(DOWNLOADERS)


def query(api: str, params: dict) -> list[dict]:
    """查询 SQLite 中的归一化业务数据（不做 Tushare 实时回源）。

    每次查询新建 Database 并从环境变量 TUSHARE_DATABASE_URL 解析地址，
    便于测试注入临时库。
    """
    _ensure_vendor_on_path()
    from database import Database  # noqa: PLC0415
    from query_service import QueryService  # noqa: PLC0415

    db = Database()
    try:
        db.create_all()
        return QueryService(db).query(api, params, allow_fallback=False)
    finally:
        db.dispose()


def download(api: str, start: str, end: str, *, force: bool = False) -> dict:
    """触发某接口的下载（需环境变量 TUSHARE_TOKEN）。"""
    _ensure_vendor_on_path()
    from downloaders.registry import DOWNLOADERS  # noqa: PLC0415

    downloader = DOWNLOADERS[api]()
    return downloader.download(start, end, force=force)
