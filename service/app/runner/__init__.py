"""打分 Runner（独立进程）：读因子段 → 跑 `.pyz` 模型 → 写分数段。

阶段三只落骨架（P3-05）：加载不可变 `runner-config.json`、心跳、优雅退出；
因子读取/模型调用/分数写入分别在 P3-06/P3-07/P3-08 接入。
"""

from .config import ConfigError, RunnerConfig, load_config  # noqa: F401
