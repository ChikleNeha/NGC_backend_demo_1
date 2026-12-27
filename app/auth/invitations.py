"""Invitation only staff accounts (spec 5.3, 5.4)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial

import structlog
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError, ErrorCode
from app.auth.admin_guard import add_staff, audit, count_active_admins, lock_admin_changes
from app.auth.crypto import FieldCipher, email_hash, new_token, new_ulid, token_hash
from app.auth.delivery import DeliveryError, InviteSender
from app.config import Settings
from app.db.models import StaffUser
from app.db.models.identity import StaffInvitation

INVITE_HOURS = 24
INVALID = "The invitation is not valid or has expired."
HAS_ACCOUNT = "This email already has a staff account."
NEEDS_APPROVAL = "A second admin must approve this role."


@dataclass(frozen=True)
class CreatedInvitation:
    invitation_id: str
    expires_at: datetime
    # Run after the response. Hidden from repr because it holds the raw token.
    send: Callable[[], Awaitable[None]] = field(repr=False)


@dataclass(frozen=True)
class InvitationView:
    invitation_id: str
    email: str
    role: str
    department_id: str | None
    expires_at: datetime
    accepted_at: datetime | None


def _context(invitation_id: str) -> str:
    return f"staff_invitations.email:{invitation_id}"


class InvitationService:
    def __init__(
        self,
        db: async_sessionmaker[AsyncSession],
        cipher: FieldCipher,
        sender: InviteSender,
        settings: Settings,
    ) -> None:
        self._db = db
        self._cipher = cipher
        self._sender = sender
        self._settings = settings

    async def create(
        self, inviter_id: str, email: str, role: str, department_id: str | None
    ) -> CreatedInvitation:
        email = email.strip().lower()
        self._check_domain(email)
        if role == "officer" and not department_id:
            raise AppError(ErrorCode.VALIDATION_ERROR, "An officer needs a department.")
        hashed = email_hash(self._settings.phone_pepper, email)
        invitation_id, token = new_ulid(), new_token()
        encrypted = self._cipher.encrypt(email, _context(invitation_id))

        async with self._db.begin() as db:
            await lock_admin_changes(db)
            now = datetime.now(UTC)
            inviter = await db.get(StaffUser, inviter_id)
            if inviter is None or not inviter.active or inviter.role != "admin":
                raise AppError(ErrorCode.FORBIDDEN)
            if await db.scalar(select(StaffUser.staff_id).where(StaffUser.email_hash == hashed)):
                raise AppError(ErrorCode.CONFLICT, HAS_ACCOUNT)
            if department_id and not await db.scalar(
                text("SELECT 1 FROM departments WHERE department_id = :id"),
                {"id": department_id},
            ):
                raise AppError(ErrorCode.VALIDATION_ERROR, "Unknown department.")
            # A new invitation replaces earlier pending ones for the same email.
            replaced = await db.scalars(
                update(StaffInvitation)
                .where(
                    StaffInvitation.email_hash == hashed,
                    StaffInvitation.accepted_at.is_(None),
                    StaffInvitation.expires_at > now,
                )
                .values(expires_at=now)
                .returning(StaffInvitation.id)
            )
            replaced_ids = replaced.all()
            if role == "admin":
                await self._check_admin_invite(db, now)
            expires_at = now + timedelta(hours=INVITE_HOURS)
            db.add(
                StaffInvitation(
                    id=invitation_id,
                    email_hash=hashed,
                    email_enc=encrypted.blob,
                    email_key_id=encrypted.key_id,
                    role=role,
                    department_id=department_id,
                    token_hash=token_hash(token),
                    invited_by=inviter_id,
                    expires_at=expires_at,
                )
            )
            await audit(
                db,
                "staff_invited",
                "ADMIN",
                inviter_id,
                invitation_id=invitation_id,
                role=role,
                department_id=department_id,
            )
            for old_id in replaced_ids:
                await audit(
                    db,
                    "invitation_replaced",
                    "ADMIN",
                    inviter_id,
                    invitation_id=old_id,
                    replaced_by=invitation_id,
                )
        return CreatedInvitation(invitation_id, expires_at, partial(self._deliver, email, token))

    async def accept(self, token: str) -> str:
        """The emailed token proves the address. No session is created."""
        async with self._db.begin() as db:
            await lock_admin_changes(db)
            now = datetime.now(UTC)
            invite = await db.scalar(
                select(StaffInvitation).where(
                    StaffInvitation.token_hash == token_hash(token),
                    StaffInvitation.accepted_at.is_(None),
                    StaffInvitation.expires_at > now,
                )
            )
            if invite is None:
                raise AppError(ErrorCode.UNAUTHENTICATED, INVALID)
            email = self._cipher.decrypt(invite.email_key_id, invite.email_enc, _context(invite.id))
            self._check_domain(email)  # the allowlist may have changed since the invite
            if await db.scalar(
                select(StaffUser.staff_id).where(StaffUser.email_hash == invite.email_hash)
            ):
                raise AppError(ErrorCode.CONFLICT, HAS_ACCOUNT)
            if invite.role == "admin" and await count_active_admins(db) >= 2:
                raise AppError(ErrorCode.CONFLICT, NEEDS_APPROVAL)
            staff_id = await add_staff(
                db,
                self._cipher,
                email=email,
                email_hash=invite.email_hash,
                role=invite.role,
                department_id=invite.department_id,
            )
            invite.accepted_at = now
            actor = "ADMIN" if invite.role == "admin" else "OFFICER"
            await audit(db, "invitation_accepted", actor, staff_id, invitation_id=invite.id)
        return staff_id

    async def list_page(self, limit: int, before: str | None = None) -> list[InvitationView]:
        """Newest first. `before` is the last id of the previous page."""
        query = select(StaffInvitation).order_by(StaffInvitation.id.desc()).limit(limit)
        if before:
            query = query.where(StaffInvitation.id < before)
        async with self._db() as db:
            rows = list(await db.scalars(query))
        return [
            InvitationView(
                row.id,
                self._cipher.decrypt(row.email_key_id, row.email_enc, _context(row.id)),
                row.role,
                row.department_id,
                row.expires_at,
                row.accepted_at,
            )
            for row in rows
        ]

    async def _check_admin_invite(self, db: AsyncSession, now: datetime) -> None:
        if await count_active_admins(db) >= 2:
            raise AppError(ErrorCode.CONFLICT, NEEDS_APPROVAL)
        pending = await db.scalar(
            select(StaffInvitation.id).where(
                StaffInvitation.role == "admin",
                StaffInvitation.accepted_at.is_(None),
                StaffInvitation.expires_at > now,
            )
        )
        if pending:
            raise AppError(ErrorCode.CONFLICT, "An admin invitation is already pending.")

    def _check_domain(self, email: str) -> None:
        allowed = [d.lower() for d in self._settings.staff_email_domains]
        if email.rpartition("@")[2] not in allowed:
            raise AppError(ErrorCode.VALIDATION_ERROR, "This email domain is not allowed.")

    async def _deliver(self, email: str, token: str) -> None:
        try:
            await self._sender.send_invite(email, token, INVITE_HOURS)
        except DeliveryError:
            structlog.get_logger(__name__).error("invite_delivery_failed")
