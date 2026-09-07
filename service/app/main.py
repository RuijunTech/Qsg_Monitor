"""FastAPI 应用入口（M4 骨架）。

独立租户体系（ADR-0001），不依赖 QuantNext_QSG 终端认证。
"""

import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI

from . import state
from .ai_generation.routes import router as ai_router
from .auth.routes import router as auth_router
from .datasources.routes import router as datasources_router
from .ingress.mock_source import MockAggregationSource
from .sse.endpoint import router as sse_router
from .subscriptions.routes import router as subs_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动 mock 聚合层数据源，把记录灌进 bus；关闭时取消。
    source = MockAggregationSource(state.bus)
    task = asyncio.create_task(source.run())
    yield
    task.cancel()


def create_app() -> FastAPI:
    app = FastAPI(title="Qsg_Monitor", version="0.1.0", lifespan=lifespan)

    app.include_router(auth_router)
    app.include_router(subs_router)
    app.include_router(sse_router)
    app.include_router(ai_router)
    app.include_router(datasources_router)

    @app.get("/")
    def root() -> dict:
        return {"service": "Qsg_Monitor", "status": "ok"}

    # TODO(M4+)：引入运维角色鉴权后，/health 迁移到 app/health/ 路由（或改 /internal/health）。
    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    return app


app = create_app()
