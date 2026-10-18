"""评分链路 supervisor（独立进程，127.0.0.1 控制面 + 外部令牌）。

由 FastAPI 启动时拉起，负责：因子/打分进程与 Runner 的生命周期、共享内存段分配、
心跳与 ppid 看护。第一阶段只落控制面骨架（P3-01），进程管理细节见 P3-02/P3-03。
"""

from .control_server import (  # noqa: F401
    TOKEN_ENV,
    ManagedProcess,
    SupervisorState,
    create_app,
    parent_alive,
)
