"""开发期导出封装：把 /srv/quote 落库 mdbx.dat 稀疏复制到本地可写目录后导出 tick CSV。

MDBX 只读打开仍需写 mdbx.lck；/srv/quote 目录不可写，故复制到本地目录规避。
mdbx.dat 为稀疏文件，cp --sparse=always 秒级完成。
"""

import os
import subprocess

SRV_QUOTE_DATA = "/srv/quote/data"
QUOTE_EXPORT_BIN = "/srv/quote/bin/quote_export"


def build_export_commands(trade_date: str, work_dir: str) -> list[list[str]]:
    """返回导出命令序列（不执行）。

    顺序：mkdir -p → cp --sparse=always → quote_export
    """
    day_dir = os.path.join(work_dir, trade_date)
    src_dat = f"{SRV_QUOTE_DATA}/{trade_date}/mdbx.dat"
    out_dir = os.path.join(work_dir, f"{trade_date}_csv")
    return [
        ["mkdir", "-p", day_dir],
        ["cp", "--sparse=always", src_dat, os.path.join(day_dir, "mdbx.dat")],
        [QUOTE_EXPORT_BIN, day_dir, "--out", out_dir],
    ]


def export_tick_csv(trade_date: str, work_dir: str) -> str:
    """执行导出命令序列，返回 tick.csv 路径。

    任一命令退出码非零时抛 RuntimeError。
    """
    for cmd in build_export_commands(trade_date, work_dir):
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError(
                f"导出失败 {' '.join(cmd)}: {result.stderr.strip()}"
            )
    return os.path.join(work_dir, f"{trade_date}_csv", "tick.csv")
