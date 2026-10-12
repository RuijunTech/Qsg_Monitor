"""Tushare HTTP API 客户端。

Token 优先读环境变量 TUSHARE_TOKEN，其次读 ~/.tushare_token (TOKEN=xxx 格式)。
"""
import os
from pathlib import Path

import httpx

TOKEN_FILE = str(Path("~/.tushare_token").expanduser())
TUSHARE_URL = "https://api.tushare.pro"


def load_token() -> str:
    """读取 Tushare token。

    优先顺序：TUSHARE_TOKEN 环境变量 > ~/.tushare_token 文件 (TOKEN=xxx)。
    两者均缺失时抛 RuntimeError。
    """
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
    """轻量 Tushare HTTP 客户端，封装 POST /api 调用。"""

    def __init__(self, token: str, timeout: float = 20.0) -> None:
        self._token = token
        self._http = httpx.Client(timeout=timeout)

    def fetch(self, api: str, params: dict, fields: str = "") -> list[dict]:
        """调用 Tushare API，返回 list[dict]。

        Args:
            api: Tushare 接口名，如 "kpl_concept_cons"。
            params: 接口参数字典。
            fields: 逗号分隔的字段名，空字符串表示返回全部字段。

        Returns:
            每行数据对应一个 dict，key 为字段名。

        Raises:
            RuntimeError: 接口返回 code != 0，或 HTTP 请求失败。
        """
        resp = self._http.post(
            TUSHARE_URL,
            json={
                "api_name": api,
                "token": self._token,
                "params": params,
                "fields": fields,
            },
        )
        resp.raise_for_status()
        body = resp.json()
        if body.get("code") != 0:
            raise RuntimeError(
                f"Tushare {api} 返回错误: code={body.get('code')} msg={body.get('msg')}"
            )
        data = body["data"]
        fields_list = data["fields"]
        return [dict(zip(fields_list, row)) for row in data["items"]]

    def get_trade_dates(
        self, start: str, end: str, n: int | None = None
    ) -> list[str]:
        """返回 [start, end] 内的交易日列表（YYYYMMDD，降序）。

        Args:
            start: 起始日期，格式 YYYYMMDD。
            end: 结束日期，格式 YYYYMMDD。
            n: 最多返回条数；None 表示返回全部。

        Returns:
            交易日字符串列表，降序排列。
        """
        rows = self.fetch(
            "trade_cal",
            {"exchange": "SSE", "start_date": start, "end_date": end, "is_open": "1"},
            "cal_date",
        )
        dates = sorted((r["cal_date"] for r in rows), reverse=True)
        return dates[:n] if n is not None else dates

    def stock_st(self, trade_date: str) -> list[dict]:
        """当日 ST 股票列表（Tushare ``stock_st``，doc 397）。

        出参：``ts_code / name / trade_date / type / type_name``。
        """
        return self.fetch(
            "stock_st",
            {"trade_date": trade_date},
            "ts_code,name,trade_date,type,type_name",
        )

    def close(self) -> None:
        """关闭底层 HTTP 连接池。"""
        self._http.close()

    def __enter__(self) -> "TushareClient":
        return self

    def __exit__(self, *_) -> None:
        self.close()
