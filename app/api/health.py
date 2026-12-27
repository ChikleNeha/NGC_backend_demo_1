"""Health endpoints (spec 12). Public, so responses carry no dependency details."""

import asyncio
import inspect
from dataclasses import dataclass
from pathlib import Path

import structlog
from alembic.script import ScriptDirectory
from fastapi import APIRouter, Request
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.api.errors import AppError, ErrorCode

CHECK_TIMEOUT_SECONDS = 2.0
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"

router = APIRouter(tags=["health"])


@dataclass(frozen=True)
class Revisions:
    """The migrations shipped with this build."""

    heads: frozenset[str]
    known: frozenset[str]


def load_revisions() -> Revisions:
    script = ScriptDirectory(str(MIGRATIONS_DIR))
    return Revisions(
        heads=frozenset(script.get_heads()),
        known=frozenset(revision.revision for revision in script.walk_revisions()),
    )


def migrations_applied(applied: frozenset[str], revisions: Revisions) -> bool:
    """True if the database is at this build's head, or ahead of it.

    "Ahead" (a revision this build does not know) keeps a rolled back image ready,
    which expand then contract allows (spec 18.3).
    """
    if not applied:
        return False
    return revisions.heads <= applied or bool(applied - revisions.known)


async def _database_ready(engine: AsyncEngine, revisions: Revisions) -> bool:
    logger = structlog.get_logger(__name__)
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
            async with engine.connect() as connection:
                result = await connection.execute(text("SELECT version_num FROM alembic_version"))
                applied = frozenset(str(value) for value in result.scalars())
    except Exception:  # any failure means not ready
        logger.warning("readiness_database_failed", exc_info=True)
        return False

    if not migrations_applied(applied, revisions):
        logger.warning("readiness_migrations_pending")
        return False
    return True


async def _redis_ready(client: Redis) -> bool:
    try:
        async with asyncio.timeout(CHECK_TIMEOUT_SECONDS):
            reply = client.ping()
            if inspect.isawaitable(reply):  # redis-py types ping as sync or async
                await reply
    except Exception:  # Redis is disposable, so this only degrades
        structlog.get_logger(__name__).warning("readiness_redis_failed", exc_info=True)
        return False
    return True


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
async def readyz(request: Request) -> dict[str, str]:
    state = request.app.state
    database_ok, *redis_ok = await asyncio.gather(
        _database_ready(state.engine, state.revisions),
        *(_redis_ready(client) for client in state.redis_clients),
    )
    if not database_ok:
        raise AppError(ErrorCode.DEPENDENCY_UNAVAILABLE)
    return {"status": "ok" if all(redis_ok) else "degraded"}


@router.get("/startupz")
async def startupz(request: Request) -> dict[str, str]:
    if not getattr(request.app.state, "started", False):
        raise AppError(ErrorCode.DEPENDENCY_UNAVAILABLE)
    return {"status": "ok"}
