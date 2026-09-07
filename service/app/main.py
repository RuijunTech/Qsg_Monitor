"""FastAPI 应用入口（M1 骨架）。

独立租户体系（ADR-0001），不依赖 QuantNext_QSG 终端认证。
"""

from fastapi import FastAPI


def create_app() -> FastAPI:
    app = FastAPI(title="Qsg_Monitor", version="0.1.0")

    @app.get("/")
    def root() -> dict:
        return {"service": "Qsg_Monitor", "status": "ok"}

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    return app


app = create_app()
