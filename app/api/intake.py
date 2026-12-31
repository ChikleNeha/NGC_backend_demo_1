"""Intake sessions: start, edit the draft and submit (spec 9.2, 12.2, 8.6). No LLM."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Auth, CurrentPrincipal, OptionalPrincipal
from app.api.idempotency import claim
from app.api.staff_complaints import get_db
from app.auth.crypto import FieldCipher
from app.auth.permissions import Permission, check
from app.auth.rate_limit import Rule
from app.domain.intake import (
    DraftFields,
    DraftView,
    build_draft_view,
    open_session,
    start_session,
    update_draft,
)
from app.domain.submit import SubmitIn, SubmitOut, replayed_submission, submit_complaint

router = APIRouter(prefix="/v1/intake", tags=["intake"])
INTAKE_HEADER = "X-Intake-Token"
SUBMIT_RULE = Rule("complaint_submit", 5, 60 * 60)

Db = Annotated[AsyncSession, Depends(get_db)]
Language = Literal["en", "mr", "hi"]


class StartIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: Language = "en"
    filed_for_other: StrictBool = False


class DraftOut(BaseModel):
    draft: dict[str, Any]
    required_fields: list[dict[str, Any]]
    answers: dict[str, Any]
    missing_required: list[str]
    invalid_fields: list[str]
    next_question_key: str | None
    evidence_mode: str | None


class StartOut(DraftOut):
    session_id: str
    intake_token: str | None = None


def _draft_out(view: DraftView) -> DraftOut:
    return DraftOut(
        draft=view.draft,
        required_fields=view.required_fields,
        answers=view.answers,
        missing_required=view.missing_required,
        invalid_fields=view.invalid_fields,
        next_question_key=view.next_question_key,
        evidence_mode=view.evidence_mode,
    )


def _cipher(auth: Auth) -> FieldCipher:
    return FieldCipher.from_settings(auth.settings)


def _token(request: Request) -> str | None:
    return request.headers.get(INTAKE_HEADER) or None


@router.post("/sessions", status_code=201, response_model=StartOut)
async def start_intake(
    body: StartIn,
    request: Request,
    principal: OptionalPrincipal,
    db: Db,
    auth: Auth,
) -> Response:
    if principal is not None:
        check(principal, Permission.FILE_COMPLAINT)

    entry = await claim(db, request, auth.settings, principal, "intake.start", body)
    if entry.replay is not None:
        return entry.replay

    intake, token = await start_session(
        db,
        language=body.language,
        filed_for_other=body.filed_for_other,
        citizen_id=principal.subject_id if principal else None,
        settings=auth.settings,
    )
    view = await build_draft_view(db, intake, _cipher(auth))
    out = StartOut(
        session_id=intake.session_id,
        intake_token=token,
        draft=view.draft,
        required_fields=view.required_fields,
        answers=view.answers,
        missing_required=view.missing_required,
        invalid_fields=view.invalid_fields,
        next_question_key=view.next_question_key,
        evidence_mode=view.evidence_mode,
    )
    return await entry.finish(201, out)


@router.get("/sessions/{session_id}", response_model=DraftOut)
async def resume_intake(
    session_id: str,
    request: Request,
    response: Response,
    principal: OptionalPrincipal,
    db: Db,
    auth: Auth,
) -> DraftOut:
    """Resume a draft for its signed-in owner or with the matching anonymous token."""
    if principal is not None:
        check(principal, Permission.FILE_COMPLAINT)
    intake = await open_session(
        db,
        session_id,
        citizen_id=principal.subject_id if principal else None,
        token=_token(request),
    )
    view = await build_draft_view(db, intake, _cipher(auth))
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return _draft_out(view)


@router.patch("/sessions/{session_id}", response_model=DraftOut)
async def edit_intake(
    session_id: str,
    body: DraftFields,
    request: Request,
    principal: OptionalPrincipal,
    db: Db,
    auth: Auth,
) -> DraftOut:
    if principal is not None:
        check(principal, Permission.FILE_COMPLAINT)

    intake = await open_session(
        db,
        session_id,
        citizen_id=principal.subject_id if principal else None,
        token=_token(request),
    )
    cipher = _cipher(auth)
    await update_draft(db, intake, body, cipher, settings=auth.settings)
    view = await build_draft_view(db, intake, cipher)
    await db.commit()
    return _draft_out(view)


@router.post("/sessions/{session_id}/submit", response_model=SubmitOut)
async def submit_intake(
    session_id: str,
    body: SubmitIn,
    request: Request,
    principal: CurrentPrincipal,
    db: Db,
    auth: Auth,
) -> Response:
    check(principal, Permission.FILE_COMPLAINT)

    entry = await claim(db, request, auth.settings, principal, "intake.submit", body)
    if entry.replay is not None:
        return entry.replay

    # Permanent retry safety: a previously stored client submission returns its
    # original complaint even after the 24h Idempotency-Key row was purged.
    if body.client_submission_id:
        replay = await replayed_submission(
            db,
            citizen_id=principal.subject_id,
            client_submission_id=body.client_submission_id,
        )
        if replay is not None:
            return await entry.finish(200, replay)

    # One transaction from claim to finish: a refusal rolls the key back.
    decision = await auth.limiter.hit([(SUBMIT_RULE, principal.subject_id)])
    decision.raise_if_blocked()

    out = await submit_complaint(
        db,
        session_id,
        body,
        citizen_id=principal.subject_id,
        token=_token(request),
        cipher=_cipher(auth),
        settings=auth.settings,
    )
    response: JSONResponse = await entry.finish(200, out)
    response.headers.update(decision.headers())
    return response
