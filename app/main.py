"""API entry point. Run with the factory: app.main:create_app."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import health
from app.api.errors import register_error_handlers
from app.config import Settings, get_settings
from app.db.session import create_db_engine
from app.observability.logging import configure_logging
from app.observability.trace import TraceIdMiddleware
from app.redis_client import create_redis_client


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or get_settings()  # fails here on missing or unsafe values
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.revisions = health.load_revisions()
        app.state.engine = create_db_engine(config.database_url)
        app.state.redis_clients = (
            create_redis_client(config.redis_broker_url),
            create_redis_client(config.redis_cache_url),
        )
        app.state.started = True
        try:
            yield
        finally:
            app.state.started = False
            for client in app.state.redis_clients:
                await client.aclose()
            await app.state.engine.dispose()

    app = FastAPI(title="Constellation Civic", lifespan=lifespan)
    app.add_middleware(TraceIdMiddleware)
    register_error_handlers(app)
    app.include_router(health.router)
    return app
