"""Staff invitations for admins (spec 5.3, 12.2). Both routes need a recent step up."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request
from pydantic import Field

from app.api.auth import Body, Email, no_store
from app.api.deps import require
from app.auth.invitations import InvitationService
from app.auth.permissions import Permission
from app.auth.sessions import Principal

router = APIRouter(
    prefix="/v1/admin/staff/invitations", tags=["admin"], dependencies=[Depends(no_store)]
)

Admin = Annotated[Principal, Depends(require(Permission.MANAGE_STAFF))]


def get_invitations(request: Request) -> InvitationService:
    service: InvitationService = request.app.state.invitations
    return service


Invitations = Annotated[InvitationService, Depends(get_invitations)]


class InviteIn(Body):
    email: Email
    role: Literal["officer", "admin"]
    department_id: str | None = Field(default=None, min_length=1, max_length=64)


class InviteOut(Body):
    invitation_id: str
    expires_at: datetime


class InvitationOut(Body):
    invitation_id: str
    email: str
    role: str
    department_id: str | None
    expires_at: datetime
    accepted_at: datetime | None


class InvitationPage(Body):
    items: list[InvitationOut]
    next_cursor: str | None


@router.post("", status_code=201)
async def invite(
    body: InviteIn, principal: Admin, service: Invitations, tasks: BackgroundTasks
) -> InviteOut:
    created = await service.create(principal.subject_id, body.email, body.role, body.department_id)
    tasks.add_task(created.send)
    return InviteOut(invitation_id=created.invitation_id, expires_at=created.expires_at)


@router.get("")
async def list_invitations(
    principal: Admin,
    service: Invitations,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=26, max_length=26)] = None,
) -> InvitationPage:
    rows = await service.list_page(limit + 1, cursor)  # one extra shows if there is more
    page = rows[:limit]
    return InvitationPage(
        items=[InvitationOut.model_validate(row, from_attributes=True) for row in page],
        next_cursor=page[-1].invitation_id if len(rows) > limit else None,
    )
