"""qlib_pipeline 的可打桩间接层（测试用），且不受 ModelAdapter 模块缓存清理影响。

``ModelAdapter`` 加载新式模型时会把 ``app.models.qlib_pipeline`` 从 sys.modules
删掉重导（入口是完整模块路径，缓存清理逻辑认为它属于某个 expanded 目录）；
本模块**不是**它的子模块，不会被清理，因此测试在这里打桩能跨重导生效。
"""

from __future__ import annotations

import pickle
from pathlib import Path


def load_pickle(path: Path):
    """加载可信权重（pickle 会执行代码：bundle 目录必须由可信方放置）。"""
    with open(path, "rb") as fh:
        return pickle.load(fh)
