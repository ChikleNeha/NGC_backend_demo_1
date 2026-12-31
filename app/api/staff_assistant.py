"""Staff assistant endpoints (Phase 5 Slice C, spec 9.2).

Staff tools are read-only or draft-only. This endpoint runs one catalog tool through the
§9.1 wrapper under the existing STAFF_ASSISTANT permission and department scope. It does
not expose any decision or close action.
"""

from __future__ import annotations

import time
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.deps import Auth, require
from app.api.errors import AppError, ErrorCode
from app.api.staff_complaints import get_db
from app.auth.crypto import new_ulid
from app.auth.permissions import Permission
from app.auth.sessions import Principal
from app.domain.assistant.tools.registry import (
    ToolContext,
    ToolEnvelope,
    ToolErrorCode,
    execute_tool,
    registry,
)

router = APIRouter(prefix="/v1/staff/assistant", tags=["staff-assistant"])

StaffCaller = Annotated[Principal, Depends(require(Permission.STAFF_ASSISTANT))]


class ToolCallIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    arguments: dict[str, Any] = {}


def _session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "session_factory", None
    )
    if factory is None:
        raise AppError(ErrorCode.DEPENDENCY_UNAVAILABLE)
    return factory


def _raise_for_envelope(envelope: ToolEnvelope) -> None:
    if envelope.ok:
        return
    mapping = {
        ToolErrorCode.VALIDATION_ERROR: ErrorCode.VALIDATION_ERROR,
        ToolErrorCode.NOT_FOUND: ErrorCode.NOT_FOUND,
        ToolErrorCode.FORBIDDEN: ErrorCode.FORBIDDEN,
        ToolErrorCode.CONFLICT: ErrorCode.CONFLICT,
        ToolErrorCode.POLICY_BLOCKED: ErrorCode.CONFLICT,
        ToolErrorCode.RATE_LIMITED: ErrorCode.RATE_LIMITED,
        ToolErrorCode.TOOL_TIMEOUT: ErrorCode.DEPENDENCY_UNAVAILABLE,
        ToolErrorCode.UPSTREAM_UNAVAILABLE: ErrorCode.DEPENDENCY_UNAVAILABLE,
        ToolErrorCode.CIRCUIT_OPEN: ErrorCode.DEPENDENCY_UNAVAILABLE,
    }
    raise AppError(mapping.get(envelope.error.code, ErrorCode.INTERNAL_ERROR))


@router.post("/tools/{tool_name}")
async def call_staff_tool(
    tool_name: str,
    body: ToolCallIn,
    request: Request,
    principal: StaffCaller,
    db: Annotated[AsyncSession, Depends(get_db)],
    auth: Auth,
) -> dict[str, Any]:
    """Run one staff tool for the signed-in officer/admin within their scope."""
    specs = registry()
    if not specs.has(tool_name):
        raise AppError(ErrorCode.NOT_FOUND)
    spec = specs.get(tool_name)
    if principal.role not in spec.permissions:
        raise AppError(ErrorCode.FORBIDDEN)
    ctx = ToolContext(
        principal=principal,
        conversation_id="staff-assistant",
        turn_id=new_ulid(),
        language="en",
        turn_deadline=time.monotonic() + 25.0,
        trace_id=getattr(request.state, "trace_id", None),
        settings=auth.settings,
    )
    envelope, _record = await execute_tool(
        spec,
        body.arguments,
        ctx,
        session_factory=_session_factory(request),
        session=db,
    )
    _raise_for_envelope(envelope)
    if not envelope.ok:
        raise AppError(ErrorCode.INTERNAL_ERROR)
    if spec.side_effects:
        await db.commit()
    return {"tool_name": spec.name, "data": envelope.data}
