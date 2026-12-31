"""Admin staff lifecycle: list, change role/departments/activation/flags, dual control."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import no_store
from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.staff_complaints import get_db, require_step_up
from app.auth.admin_guard import count_active_admins, lock_admin_changes
from app.auth.crypto import DecryptionError, FieldCipher, new_ulid
from app.auth.otp import email_context
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.db.models import (
    AuthSession,
    Complaint,
    Department,
    Outbox,
    StaffDepartment,
    StaffRoleRequest,
    StaffUser,
)
from app.domain.audit import Detail, append_event
from app.domain.notifications import (
    TOPIC_STAFF_ACTIVATION_CHANGED,
    TOPIC_STAFF_ROLE_CHANGED,
)

router = APIRouter(prefix="/v1/admin/staff", tags=["admin"], dependencies=[Depends(no_store)])

ROLE_REQUEST_HOURS = 24
LAST_ADMIN = "The last active admin cannot be demoted or deactivated."

Admin = Annotated[Principal, Depends(require(Permission.MANAGE_STAFF))]
Db = Annotated[AsyncSession, Depends(get_db)]


class StaffPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    is_triage: StrictBool | None = None
    role: Literal["officer", "admin"] | None = None
    department_ids: list[str] | None = None
    active: StrictBool | None = None
    can_reveal_sealed: StrictBool | None = None

    @model_validator(mode="after")
    def at_least_one_change(self) -> "StaffPatch":
        if not self.model_fields_set:
            raise ValueError("Provide at least one field to change.")
        if any(
            getattr(self, name) is None and name != "department_ids"
            for name in self.model_fields_set
        ):
            raise ValueError("Fields other than department_ids cannot be null.")
        return self


class StaffOut(BaseModel):
    staff_id: str
    email: str | None = None
    name: str | None = None
    role: str
    active: bool
    is_triage: bool
    can_reveal_sealed: bool
    department_ids: list[str] = Field(default_factory=list)
    created_at: datetime | None = None
    role_request_id: str | None = None
    role_request_status: str | None = None
    role_request_expires_at: datetime | None = None


class StaffListOut(BaseModel):
    items: list[StaffOut]
    next_cursor: str | None


class RoleRequestOut(BaseModel):
    request_id: str
    target_staff_id: str
    requested_by: str
    requested_role: str
    requested_active: bool | None = None
    status: str
    second_approver_id: str | None
    created_at: datetime
    expires_at: datetime
    decided_at: datetime | None


class RoleRequestListOut(BaseModel):
    items: list[RoleRequestOut]
    next_cursor: str | None


async def _alert_if_unattended(db: AsyncSession) -> None:
    officer = select(StaffUser.staff_id).where(
        StaffUser.is_triage.is_(True), StaffUser.role == "officer", StaffUser.active == 1
    )
    if await db.scalar(officer.limit(1)) is not None:
        return
    waiting = select(Complaint.complaint_id).where(
        Complaint.status == "flagged_for_review", Complaint.department_id.is_(None)
    )
    if await db.scalar(waiting.limit(1)) is not None:
        db.add(Outbox(id=new_ulid(), topic="admin_alert.no_triage_officer", payload={}))


async def set_triage(
    db: AsyncSession,
    staff_id: str,
    value: bool,
    *,
    actor_type: str,
    actor_id: str | None = None,
) -> None:
    """Used by the API and the CLI. The caller commits."""
    staff = await db.scalar(
        select(StaffUser).where(StaffUser.staff_id == staff_id).with_for_update(key_share=True)
    )
    if staff is None:
        raise AppError(ErrorCode.NOT_FOUND)
    if value and (staff.role != "officer" or staff.active != 1):
        raise AppError(ErrorCode.VALIDATION_ERROR, "Only an active officer can do triage.")
    if staff.is_triage == value:
        return
    staff.is_triage = value
    await append_event(
        db,
        complaint_id=None,
        actor_type=actor_type,
        actor_id=actor_id,
        action="triage_changed",
        detail={"staff_id": staff_id, "is_triage": value},
    )
    if not value:
        await _alert_if_unattended(db)


def _decrypt_email(auth: Auth, staff: StaffUser) -> str | None:
    try:
        cipher = FieldCipher.from_settings(auth.settings)
        return cipher.decrypt(staff.email_key_id, staff.email_enc, email_context(staff.staff_id))
    except (AttributeError, TypeError, ValueError, DecryptionError):
        return None


async def _departments_for(db: AsyncSession, staff_ids: list[str]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {staff_id: [] for staff_id in staff_ids}
    if not staff_ids:
        return result
    rows = await db.execute(
        select(StaffDepartment.staff_id, StaffDepartment.department_id)
        .where(StaffDepartment.staff_id.in_(staff_ids))
        .order_by(StaffDepartment.staff_id, StaffDepartment.department_id)
    )
    for staff_id, department_id in rows:
        result[staff_id].append(department_id)
    return result


async def _staff_out(
    db: AsyncSession,
    auth: Auth,
    staff: StaffUser,
    *,
    departments: list[str] | None = None,
    role_request: StaffRoleRequest | None = None,
) -> StaffOut:
    if departments is None:
        found = await db.scalars(
            select(StaffDepartment.department_id)
            .where(StaffDepartment.staff_id == staff.staff_id)
            .order_by(StaffDepartment.department_id)
        )
        departments = list(found)
    return StaffOut(
        staff_id=staff.staff_id,
        email=_decrypt_email(auth, staff),
        name=staff.name,
        role=staff.role,
        active=bool(staff.active),
        is_triage=bool(staff.is_triage),
        can_reveal_sealed=bool(staff.can_reveal_sealed),
        department_ids=departments,
        created_at=staff.created_at,
        role_request_id=role_request.request_id if role_request is not None else None,
        role_request_status=role_request.status if role_request is not None else None,
        role_request_expires_at=role_request.expires_at if role_request is not None else None,
    )


async def _audit(
    db: AsyncSession,
    request: Request,
    action: str,
    actor_id: str,
    detail: Detail,
) -> None:
    await append_event(
        db,
        complaint_id=None,
        actor_type="admin",
        actor_id=actor_id,
        action=action,
        detail=detail,
        trace_id=getattr(request.state, "trace_id", None),
    )


async def _revoke_staff_sessions(db: AsyncSession, staff_id: str) -> list[str]:
    result = await db.execute(
        update(AuthSession)
        .where(
            AuthSession.subject_type == "staff",
            AuthSession.subject_id == staff_id,
            AuthSession.revoked_at.is_(None),
        )
        .values(revoked_at=func.now())
        .returning(AuthSession.token_hash)
    )
    return list(result.scalars())


async def _invalidate_tokens(auth: Auth, hashes: list[str]) -> None:
    if not hashes:
        return
    method = getattr(auth.sessions, "invalidate_tokens", None)
    if callable(method):
        await method(hashes)


def _enqueue_admin_email(db: AsyncSession, topic: str, *, staff_id: str, actor_id: str) -> None:
    # Payloads carry IDs only: no email, name, reason or session data.
    db.add(
        Outbox(
            id=new_ulid(),
            topic=topic,
            payload={"staff_id": staff_id, "actor_id": actor_id},
        )
    )


async def _create_or_get_role_request(
    db: AsyncSession,
    request: Request,
    *,
    target: StaffUser,
    requested_role: str,
    requested_active: bool | None,
    requester_id: str,
    now: datetime,
) -> StaffRoleRequest:
    existing = await db.scalar(
        select(StaffRoleRequest)
        .where(
            StaffRoleRequest.target_staff_id == target.staff_id,
            StaffRoleRequest.status == "pending",
        )
        .order_by(StaffRoleRequest.created_at.desc())
        .limit(1)
        .with_for_update()
    )
    if existing is not None:
        if existing.expires_at <= now:
            existing.status = "expired"
            existing.decided_at = now
            await _audit(
                db,
                request,
                "staff_role_request_expired",
                requester_id,
                {
                    "request_id": existing.request_id,
                    "staff_id": target.staff_id,
                    "requested_role": existing.requested_role,
                    "requested_active": existing.requested_active,
                },
            )
        elif (
            existing.requested_role == requested_role
            and existing.requested_active == requested_active
        ):
            return existing  # idempotent: same pending request, no duplicate row
        else:
            raise AppError(
                ErrorCode.CONFLICT,
                "Another role request is already pending for this staff account.",
            )

    created = StaffRoleRequest(
        request_id=new_ulid(),
        target_staff_id=target.staff_id,
        requested_by=requester_id,
        requested_role=requested_role,
        requested_active=requested_active,
        status="pending",
        created_at=now,
        expires_at=now + timedelta(hours=ROLE_REQUEST_HOURS),
    )
    db.add(created)
    await db.flush()
    await _audit(
        db,
        request,
        "staff_role_requested",
        requester_id,
        {
            "request_id": created.request_id,
            "staff_id": target.staff_id,
            "requested_role": requested_role,
            "requested_active": requested_active,
        },
    )
    return created


@router.get("", response_model=StaffListOut)
async def list_staff(
    principal: Admin,
    auth: Auth,
    db: Db,
    role: Literal["officer", "admin"] | None = None,
    department: str | None = None,
    active: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> StaffListOut:
    """List staff with SQL-side filters and stable cursor pagination."""
    query = select(StaffUser)
    if role is not None:
        query = query.where(StaffUser.role == role)
    if active is not None:
        query = query.where(StaffUser.active == (1 if active else 0))
    if department is not None:
        query = query.where(
            StaffUser.staff_id.in_(
                select(StaffDepartment.staff_id).where(StaffDepartment.department_id == department)
            )
        )
    if cursor is not None:
        query = query.where(StaffUser.staff_id > cursor)
    rows = list(await db.scalars(query.order_by(StaffUser.staff_id).limit(limit + 1)))
    page = rows[:limit]
    departments = await _departments_for(db, [row.staff_id for row in page])
    items = [await _staff_out(db, auth, row, departments=departments[row.staff_id]) for row in page]
    return StaffListOut(
        items=items,
        next_cursor=page[-1].staff_id if len(rows) > limit else None,
    )


@router.get("/role-requests", response_model=RoleRequestListOut)
async def list_role_requests(
    principal: Admin,
    db: Db,
    status: Literal["pending", "approved", "denied", "expired"] | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> RoleRequestListOut:
    query = select(StaffRoleRequest)
    if status is not None:
        query = query.where(StaffRoleRequest.status == status)
    if cursor is not None:
        query = query.where(StaffRoleRequest.request_id < cursor)
    rows = list(
        await db.scalars(query.order_by(StaffRoleRequest.request_id.desc()).limit(limit + 1))
    )
    page = rows[:limit]
    return RoleRequestListOut(
        items=[
            RoleRequestOut(
                request_id=row.request_id,
                target_staff_id=row.target_staff_id,
                requested_by=row.requested_by,
                requested_role=row.requested_role,
                requested_active=row.requested_active,
                status=row.status,
                second_approver_id=row.second_approver_id,
                created_at=row.created_at,
                expires_at=row.expires_at,
                decided_at=row.decided_at,
            )
            for row in page
        ],
        next_cursor=page[-1].request_id if len(rows) > limit else None,
    )


@router.post("/role-requests/{request_id}/approve", response_model=StaffOut)
async def approve_role_request(
    request_id: str,
    request: Request,
    auth: Auth,
    principal: Admin,
    db: Db,
) -> StaffOut:
    """Second-admin approval of a pending admin grant/removal (step up required)."""
    require_step_up(principal)
    await lock_admin_changes(db)
    role_request = await db.scalar(
        select(StaffRoleRequest).where(StaffRoleRequest.request_id == request_id).with_for_update()
    )
    if role_request is None:
        raise AppError(ErrorCode.NOT_FOUND)
    if role_request.requested_by == principal.subject_id:
        raise AppError(
            ErrorCode.FORBIDDEN, "The requesting admin cannot approve this role request."
        )

    target = await db.scalar(
        select(StaffUser)
        .where(StaffUser.staff_id == role_request.target_staff_id)
        .with_for_update()
    )
    if target is None:
        raise AppError(ErrorCode.NOT_FOUND)

    if role_request.status == "approved":
        if role_request.second_approver_id == principal.subject_id:
            return await _staff_out(db, auth, target, role_request=role_request)
        raise AppError(ErrorCode.CONFLICT, "This role request has already been approved.")
    if role_request.status != "pending":
        raise AppError(ErrorCode.CONFLICT, "This role request is no longer pending.")

    now = datetime.now(UTC)
    if role_request.expires_at <= now:
        role_request.status = "expired"
        role_request.decided_at = now
        await _audit(
            db,
            request,
            "staff_role_request_expired",
            principal.subject_id,
            {
                "request_id": role_request.request_id,
                "staff_id": role_request.target_staff_id,
                "requested_role": role_request.requested_role,
            },
        )
        await db.commit()
        raise AppError(ErrorCode.CONFLICT, "This role request has expired.")

    hashes: list[str] = []
    if role_request.requested_active is not None:
        if target.role != "admin" or target.role != role_request.requested_role:
            raise AppError(ErrorCode.CONFLICT, "The staff role changed since this request.")
        if bool(target.active) == role_request.requested_active:
            raise AppError(ErrorCode.CONFLICT, "This staff account is already in that state.")
        if (
            not role_request.requested_active
            and target.active == 1
            and await count_active_admins(db) <= 1
        ):
            raise AppError(ErrorCode.CONFLICT, LAST_ADMIN)
        target.active = 1 if role_request.requested_active else 0
        if not role_request.requested_active and target.is_triage:
            target.is_triage = False
        await _audit(
            db,
            request,
            "staff_activated" if role_request.requested_active else "staff_deactivated",
            principal.subject_id,
            {
                "staff_id": target.staff_id,
                "active": role_request.requested_active,
                "request_id": role_request.request_id,
                "requested_by": role_request.requested_by,
                "second_approver_id": principal.subject_id,
            },
        )
        _enqueue_admin_email(
            db,
            TOPIC_STAFF_ACTIVATION_CHANGED,
            staff_id=target.staff_id,
            actor_id=principal.subject_id,
        )
        if not role_request.requested_active:
            hashes.extend(await _revoke_staff_sessions(db, target.staff_id))
    else:
        if target.role == role_request.requested_role:
            raise AppError(ErrorCode.CONFLICT, "This staff account already has that role.")
        if (
            role_request.requested_role == "officer"
            and target.role == "admin"
            and target.active == 1
            and await count_active_admins(db) <= 1
        ):
            raise AppError(ErrorCode.CONFLICT, LAST_ADMIN)

        previous_role = target.role
        target.role = role_request.requested_role
        if target.role != "officer" and target.is_triage:
            target.is_triage = False
        await _audit(
            db,
            request,
            "staff_role_changed",
            principal.subject_id,
            {
                "staff_id": target.staff_id,
                "previous_role": previous_role,
                "role": target.role,
                "request_id": role_request.request_id,
                "requested_by": role_request.requested_by,
                "second_approver_id": principal.subject_id,
            },
        )
        _enqueue_admin_email(
            db,
            TOPIC_STAFF_ROLE_CHANGED,
            staff_id=target.staff_id,
            actor_id=principal.subject_id,
        )
        hashes.extend(await _revoke_staff_sessions(db, target.staff_id))

    role_request.status = "approved"
    role_request.second_approver_id = principal.subject_id
    role_request.decided_at = now
    await db.commit()
    await _invalidate_tokens(auth, hashes)
    return await _staff_out(db, auth, target, role_request=role_request)


@router.patch("/{staff_id}", response_model=StaffOut)
async def update_staff(
    staff_id: str,
    body: StaffPatch,
    request: Request,
    response: Response,
    auth: Auth,
    principal: Admin,
    db: Db,
) -> StaffOut:
    require_step_up(principal)
    fields = body.model_fields_set

    # Preserve the original is_triage-only path and its audit behaviour.
    if fields == {"is_triage"} and body.is_triage is not None:
        await set_triage(
            db, staff_id, body.is_triage, actor_type="admin", actor_id=principal.subject_id
        )
        await db.commit()
        staff = await db.get(StaffUser, staff_id)
        if staff is None:
            raise AppError(ErrorCode.NOT_FOUND)
        return await _staff_out(db, auth, staff)

    await lock_admin_changes(db)
    staff = await db.scalar(
        select(StaffUser).where(StaffUser.staff_id == staff_id).with_for_update()
    )
    if staff is None:
        raise AppError(ErrorCode.NOT_FOUND)

    new_role = staff.role if body.role is None else body.role
    new_active = bool(staff.active) if body.active is None else body.active
    if body.is_triage and (new_role != "officer" or not new_active):
        raise AppError(ErrorCode.VALIDATION_ERROR, "Only an active officer can do triage.")

    hashes: list[str] = []
    active_admins = await count_active_admins(db)

    if new_role != staff.role:
        if staff.staff_id == principal.subject_id:
            raise AppError(ErrorCode.FORBIDDEN, "You cannot change your own role.")
        if (
            new_role == "officer"
            and staff.role == "admin"
            and staff.active == 1
            and active_admins <= 1
        ):
            raise AppError(ErrorCode.CONFLICT, LAST_ADMIN)

        if active_admins > 1:
            if fields - {"role"}:
                raise AppError(
                    ErrorCode.CONFLICT,
                    "A role change awaiting approval cannot be combined with other changes.",
                )
            now = datetime.now(UTC)
            pending = await _create_or_get_role_request(
                db,
                request,
                target=staff,
                requested_role=new_role,
                requested_active=None,
                requester_id=principal.subject_id,
                now=now,
            )
            await db.commit()
            response.status_code = 202
            return await _staff_out(db, auth, staff, role_request=pending)

        previous_role = staff.role
        staff.role = new_role
        if new_role != "officer" and staff.is_triage:
            staff.is_triage = False
        await _audit(
            db,
            request,
            "staff_role_changed",
            principal.subject_id,
            {
                "staff_id": staff.staff_id,
                "previous_role": previous_role,
                "role": new_role,
            },
        )
        _enqueue_admin_email(
            db,
            TOPIC_STAFF_ROLE_CHANGED,
            staff_id=staff.staff_id,
            actor_id=principal.subject_id,
        )
        hashes.extend(await _revoke_staff_sessions(db, staff.staff_id))

    if new_active != bool(staff.active):
        if not new_active and staff.role == "admin" and staff.active == 1 and active_admins <= 1:
            raise AppError(ErrorCode.CONFLICT, LAST_ADMIN)
        if staff.role == "admin" and active_admins > 1:
            if fields - {"active"}:
                raise AppError(
                    ErrorCode.CONFLICT,
                    "An activation change awaiting approval cannot be combined with other changes.",
                )
            now = datetime.now(UTC)
            pending = await _create_or_get_role_request(
                db,
                request,
                target=staff,
                requested_role="admin",
                requested_active=new_active,
                requester_id=principal.subject_id,
                now=now,
            )
            await db.commit()
            response.status_code = 202
            return await _staff_out(db, auth, staff, role_request=pending)
        staff.active = 1 if new_active else 0
        if not new_active and staff.is_triage:
            staff.is_triage = False
        await _audit(
            db,
            request,
            "staff_activated" if new_active else "staff_deactivated",
            principal.subject_id,
            {"staff_id": staff.staff_id, "active": new_active},
        )
        _enqueue_admin_email(
            db,
            TOPIC_STAFF_ACTIVATION_CHANGED,
            staff_id=staff.staff_id,
            actor_id=principal.subject_id,
        )
        if not new_active:
            hashes.extend(await _revoke_staff_sessions(db, staff.staff_id))

    if body.department_ids is not None:
        requested = sorted(set(body.department_ids))
        if any(not department_id or len(department_id) > 64 for department_id in requested):
            raise AppError(ErrorCode.VALIDATION_ERROR, "Unknown department.")
        if requested:
            found = set(
                await db.scalars(
                    select(Department.department_id).where(Department.department_id.in_(requested))
                )
            )
            if found != set(requested):
                raise AppError(ErrorCode.VALIDATION_ERROR, "Unknown department.")
        existing = set(
            await db.scalars(
                select(StaffDepartment.department_id).where(
                    StaffDepartment.staff_id == staff.staff_id
                )
            )
        )
        if set(requested) != existing:
            await db.execute(
                delete(StaffDepartment).where(StaffDepartment.staff_id == staff.staff_id)
            )
            for department_id in requested:
                db.add(StaffDepartment(staff_id=staff.staff_id, department_id=department_id))
            await db.flush()
            removed = sorted(existing - set(requested))
            await _audit(
                db,
                request,
                "staff_departments_changed",
                principal.subject_id,
                {
                    "staff_id": staff.staff_id,
                    "department_ids": requested,
                    "removed_department_ids": removed,
                },
            )
            if removed:
                hashes.extend(await _revoke_staff_sessions(db, staff.staff_id))

    if body.can_reveal_sealed is not None and bool(staff.can_reveal_sealed) != bool(
        body.can_reveal_sealed
    ):
        previous_reveal = bool(staff.can_reveal_sealed)
        staff.can_reveal_sealed = body.can_reveal_sealed
        await _audit(
            db,
            request,
            "staff_reveal_changed",
            principal.subject_id,
            {"staff_id": staff.staff_id, "can_reveal_sealed": bool(body.can_reveal_sealed)},
        )
        if previous_reveal and not body.can_reveal_sealed:
            hashes.extend(await _revoke_staff_sessions(db, staff.staff_id))

    if body.is_triage is not None and bool(staff.is_triage) != bool(body.is_triage):
        staff.is_triage = body.is_triage
        await _audit(
            db,
            request,
            "triage_changed",
            principal.subject_id,
            {"staff_id": staff.staff_id, "is_triage": bool(body.is_triage)},
        )
        if not body.is_triage:
            await _alert_if_unattended(db)

    await db.commit()
    await _invalidate_tokens(auth, hashes)
    return await _staff_out(db, auth, staff)
