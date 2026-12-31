"""API entry point. Run with the factory: app.main:create_app."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import (
    admin_audit,
    admin_autonomy,
    admin_demo,
    admin_escalation,
    admin_ingest,
    admin_invitations,
    admin_knowledge,
    admin_ops,
    admin_policy,
    admin_promises,
    admin_reference,
    admin_staff,
    assistant,
    auth,
    complaints,
    health,
    idempotency,
    intake,
    knowledge,
    reference,
    staff_assistant,
    staff_clusters,
    staff_complaints,
    staff_hotspots,
    staff_search,
    staff_work_orders,
)
from app.api.deps import CSRF_HEADER, DEVICE_HEADER, AuthServices
from app.api.errors import register_error_handlers
from app.auth.crypto import FieldCipher
from app.auth.delivery import create_email_sender, create_sms_sender
from app.auth.invitations import InvitationService
from app.auth.otp import OtpService
from app.auth.rate_limit import RateLimiter
from app.auth.sessions import SessionService
from app.config import Settings, get_settings
from app.db.session import create_db_engine, create_session_factory
from app.observability.logging import configure_logging
from app.observability.trace import TRACE_HEADER, TraceIdMiddleware
from app.redis_client import create_redis_client


def create_app(settings: Settings | None = None) -> FastAPI:
    config = settings or get_settings()  # fails here on missing or unsafe values
    email, sms = create_email_sender(config), create_sms_sender(config)
    configure_logging()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.revisions = health.load_revisions()
        app.state.engine = create_db_engine(config.database_url)
        app.state.redis_clients = (
            create_redis_client(config.redis_broker_url),
            create_redis_client(config.redis_cache_url),
        )
        db = create_session_factory(app.state.engine)
        app.state.session_factory = db
        cache = app.state.redis_clients[1]
        limiter = RateLimiter(cache)
        app.state.auth = AuthServices(
            sessions=SessionService(db, cache, config),
            otp=OtpService(db, limiter, FieldCipher.from_settings(config), email, sms, config),
            limiter=limiter,
            settings=config,
        )
        app.state.invitations = InvitationService(
            db, FieldCipher.from_settings(config), email, config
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
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[origin for origin in config.cors_origins if "*" not in origin],
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "Accept-Language",
            CSRF_HEADER,
            DEVICE_HEADER,
            auth.TRANSPORT_HEADER,
            idempotency.KEY_HEADER,
            intake.INTAKE_HEADER,
        ],
        expose_headers=[
            TRACE_HEADER,
            "Retry-After",
            "RateLimit-Limit",
            "RateLimit-Remaining",
            "RateLimit-Reset",
        ],
    )
    register_error_handlers(app)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(admin_invitations.router)
    app.include_router(staff_complaints.router)
    app.include_router(staff_work_orders.router)
    app.include_router(admin_staff.router)
    app.include_router(admin_audit.router)
    app.include_router(admin_ingest.router)
    app.include_router(admin_knowledge.router)
    app.include_router(admin_policy.router)
    app.include_router(admin_autonomy.router)
    app.include_router(admin_promises.router)
    app.include_router(admin_demo.router)
    app.include_router(admin_escalation.router)
    app.include_router(admin_reference.router)
    app.include_router(admin_ops.router)
    app.include_router(intake.router)
    app.include_router(reference.router)
    app.include_router(complaints.router)
    app.include_router(knowledge.router)
    app.include_router(staff_search.router)
    app.include_router(staff_clusters.router)
    app.include_router(staff_hotspots.router)
    app.include_router(assistant.router)
    app.include_router(staff_assistant.router)
    return app
