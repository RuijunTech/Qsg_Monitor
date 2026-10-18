"""`python -m app.supervisor` 入口（由 FastAPI 拉起，不手工常驻）。

环境变量：
- `QSG_SUPERVISOR_TOKEN`：必需，父进程生成的内部令牌；
- `QSG_SUPERVISOR_PORT` / `--port`：监听端口（默认 8765，父进程会显式传）；
- `QSG_SUPERVISOR_HOST`：固定 127.0.0.1，不接受外部覆盖到 0.0.0.0。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys

import uvicorn

from .control_server import TOKEN_ENV, create_app, start_ppid_watchdog

logger = logging.getLogger("qsg.supervisor")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.supervisor")
    parser.add_argument("--port", type=int, default=int(os.getenv("QSG_SUPERVISOR_PORT", "8765")))
    parser.add_argument("--log-level", default=os.getenv("QSG_SUPERVISOR_LOG_LEVEL", "info"))
    parser.add_argument("--ppid-check-interval", type=float, default=1.0)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    token = os.getenv(TOKEN_ENV, "").strip()
    if not token:
        print(f"缺少环境变量 {TOKEN_ENV}（由父进程 FastAPI 注入）", file=sys.stderr)
        return 2

    logging.basicConfig(level=args.log_level.upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    app = create_app(token)
    start_ppid_watchdog(app.state.supervisor, interval=args.ppid_check_interval)
    logger.info("supervisor 启动：127.0.0.1:%s（ppid=%s）", args.port, os.getppid())
    try:
        uvicorn.run(app, host="127.0.0.1", port=args.port, log_level=args.log_level)
    finally:
        registry = getattr(app.state, "chain_registry", None)
        if registry is not None:
            registry.stop_all()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
