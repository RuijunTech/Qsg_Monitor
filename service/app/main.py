"""FastAPI 应用入口（M1 骨架）。

独立租户体系（ADR-0001），不依赖 QuantNext_QSG 终端认证。
"""

from fastapi import FastAPI


def create_app() -> FastAPI:
    app = FastAPI(title="Qsg_Monitor", version="0.1.0")

    @app.get("/")
    def root() -> dict:
        return {"service": "Qsg_Monitor", "status": "ok"}

    # TODO(M4)：引入 JWT 后，/health 应迁移到 app/health/ 路由（或改 /internal/health）并加运维角色鉴权，
    # 因 health 属"内部服务状态监控（仅运维/开发可见，客户不可见）"。
    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    return app


app = create_app()
