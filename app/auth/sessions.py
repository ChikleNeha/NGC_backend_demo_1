"""Opaque revocable sessions (spec 5.5). Postgres is the truth; Redis holds a short copy."""

import json
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import keyed_hash, new_token, new_ulid, token_hash
from app.config import Settings
from app.db.models import AuthSession, StaffDepartment, StaffUser

CACHE_SECONDS = 30
TOMBSTONE_SECONDS = 60
REVOKED = "revoked"

# (idle, absolute)
CITIZEN = (timedelta(minutes=30), timedelta(hours=12))
REMEMBERED = (timedelta(days=14), timedelta(days=30))
STAFF = (timedelta(minutes=20), timedelta(hours=10))


def _lifetimes(subject_type: str, remember: bool) -> tuple[timedelta, timedelta]:
    if subject_type == "staff":
        return STAFF
    return REMEMBERED if remember else CITIZEN


def _cache_key(hashed: str) -> str:
    return f"sess:{hashed}"


@dataclass(frozen=True)
class Principal:
    session_id: str
    subject_type: str
    subject_id: str
    role: str  # citizen, officer or admin
    department_ids: tuple[str, ...]
    remember: bool
    device_hash: str | None
    step_up_at: datetime | None
    transport: str = "cookie"


@dataclass(frozen=True)
class IssuedSession:
    token: str
    session_id: str
    expires_at: datetime
    remember: bool
    transport: str = "cookie"


class SessionService:
    def __init__(
        self, db: async_sessionmaker[AsyncSession], redis: Redis, settings: Settings
    ) -> None:
        self._db = db
        self._redis = redis
        self._settings = settings

    def _device_hash(self, device_id: str) -> str:
        return keyed_hash(self._settings.session_secret, "device", device_id)

    async def create(
        self,
        subject_type: str,
        subject_id: str,
        *,
        remember: bool = False,
        device_id: str | None = None,
        transport: str = "cookie",
    ) -> IssuedSession:
        remember = remember and subject_type == "citizen"  # staff cannot stay signed in
        if remember and not device_id:
            raise AppError(ErrorCode.VALIDATION_ERROR, "Staying signed in needs a device id.")
        idle, absolute = _lifetimes(subject_type, remember)
        now = datetime.now(UTC)
        token = new_token()
        session_id = new_ulid()
        async with self._db.begin() as db:
            db.add(
                AuthSession(
                    session_id=session_id,
                    subject_type=subject_type,
                    subject_id=subject_id,
                    token_hash=token_hash(token),
                    expires_at=now + absolute,
                    idle_expires_at=now + idle,
                    device_hash=self._device_hash(device_id) if device_id else None,
                    remember=int(remember),
                    transport=transport,
                )
            )
        return IssuedSession(token, session_id, now + absolute, remember, transport)

    async def resolve(self, token: str, device_id: str | None) -> Principal:
        hashed = token_hash(token)
        principal = await self._cached(hashed) or await self._load(hashed)
        if principal.remember and (
            device_id is None or self._device_hash(device_id) != principal.device_hash
        ):
            raise AppError(ErrorCode.UNAUTHENTICATED)
        return principal

    async def rotate_for_step_up(self, principal: Principal, token: str) -> IssuedSession:
        """Issue a new token for the same session and record the step up."""
        replacement = new_token()
        old_hash = token_hash(token)
        async with self._db.begin() as db:
            result = await db.execute(
                update(AuthSession)
                .where(
                    AuthSession.session_id == principal.session_id,
                    AuthSession.token_hash == old_hash,
                    AuthSession.revoked_at.is_(None),
                )
                .values(token_hash=token_hash(replacement), step_up_at=func.now())
                .returning(AuthSession.expires_at)
            )
            expires_at = result.scalar_one_or_none()
        if expires_at is None:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        await self._forget([old_hash])
        return IssuedSession(
            replacement, principal.session_id, expires_at, False, principal.transport
        )

    async def revoke(self, principal: Principal) -> None:
        await self._revoke(AuthSession.session_id == principal.session_id)

    async def revoke_others(self, principal: Principal) -> None:
        await self._revoke(
            AuthSession.subject_type == principal.subject_type,
            AuthSession.subject_id == principal.subject_id,
            AuthSession.session_id != principal.session_id,
        )

    async def invalidate_tokens(self, hashes: list[str]) -> None:
        """Tombstone hashes revoked in a caller-owned transaction (immediate cache revocation)."""
        if hashes:
            await self._forget(hashes)

    async def list_active(self, principal: Principal) -> list[AuthSession]:
        async with self._db() as db:
            rows = await db.scalars(
                select(AuthSession)
                .where(
                    AuthSession.subject_type == principal.subject_type,
                    AuthSession.subject_id == principal.subject_id,
                    AuthSession.revoked_at.is_(None),
                    AuthSession.expires_at > func.now(),
                    AuthSession.idle_expires_at > func.now(),
                )
                .order_by(AuthSession.session_id.desc())
            )
            return list(rows)

    async def _revoke(self, *conditions: object) -> None:
        async with self._db.begin() as db:
            result = await db.execute(
                update(AuthSession)
                .where(AuthSession.revoked_at.is_(None), *conditions)  # type: ignore[arg-type]
                .values(revoked_at=func.now())
                .returning(AuthSession.token_hash)
            )
            hashes = list(result.scalars())
        await self._forget(hashes)

    async def _load(self, hashed: str) -> Principal:
        now = datetime.now(UTC)
        async with self._db.begin() as db:
            row = await db.scalar(
                select(AuthSession)
                .where(
                    AuthSession.token_hash == hashed,
                    AuthSession.revoked_at.is_(None),
                    AuthSession.expires_at > now,
                    AuthSession.idle_expires_at > now,
                )
                .with_for_update()
            )
            if row is None:
                raise AppError(ErrorCode.UNAUTHENTICATED)

            role = "citizen"
            departments: tuple[str, ...] = ()
            if row.subject_type == "staff":
                staff = await db.get(StaffUser, row.subject_id)
                if staff is None or not staff.active:
                    raise AppError(ErrorCode.UNAUTHENTICATED)
                role = staff.role
                found = await db.scalars(
                    select(StaffDepartment.department_id)
                    .where(StaffDepartment.staff_id == staff.staff_id)
                    .order_by(StaffDepartment.department_id)
                )
                departments = tuple(found)

            idle, _ = _lifetimes(row.subject_type, bool(row.remember))
            row.idle_expires_at = min(row.expires_at, now + idle)
            principal = Principal(
                session_id=row.session_id,
                subject_type=row.subject_type,
                subject_id=row.subject_id,
                role=role,
                department_ids=departments,
                remember=bool(row.remember),
                device_hash=row.device_hash,
                step_up_at=row.step_up_at,
                transport=row.transport,
            )
            seconds_left = int((row.idle_expires_at - now).total_seconds())
        await self._store(hashed, principal, min(CACHE_SECONDS, seconds_left))
        return principal

    async def _cached(self, hashed: str) -> Principal | None:
        try:
            raw = await self._redis.get(_cache_key(hashed))
        except RedisError:
            return None  # Postgres still answers
        if raw is None:
            return None
        if raw == REVOKED:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        data = json.loads(raw)
        step_up_at = data.pop("step_up_at")
        departments = data.pop("department_ids")
        return Principal(
            **data,
            department_ids=tuple(departments),
            step_up_at=datetime.fromisoformat(step_up_at) if step_up_at else None,
        )

    async def _store(self, hashed: str, principal: Principal, seconds: int) -> None:
        if seconds <= 0:
            return
        data = asdict(principal)
        data["step_up_at"] = principal.step_up_at.isoformat() if principal.step_up_at else None
        try:
            # nx: never overwrite a revoked marker written while we were reading
            await self._redis.set(_cache_key(hashed), json.dumps(data), ex=seconds, nx=True)
        except RedisError:
            return

    async def _forget(self, hashes: list[str]) -> None:
        try:
            for hashed in hashes:
                await self._redis.set(_cache_key(hashed), REVOKED, ex=TOMBSTONE_SECONDS)
        except RedisError:
            # Revoked in Postgres, but a cached copy could live up to CACHE_SECONDS.
            raise AppError(ErrorCode.DEPENDENCY_UNAVAILABLE) from None
