"""Shared complaint read views (spec 9.2, 12.2).

Both the citizen REST API and the assistant read tools use these helpers so the
masking, sealing and localization rules live in one place.
"""

from __future__ import annotations

import base64
import binascii
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.errors import AppError, ErrorCode
from app.auth.sessions import Principal
from app.db.models import (
    Category,
    Citizen,
    Complaint,
    ComplaintEvent,
    Department,
    EscalationEvent,
    Promise,
    WorkOrder,
)
from app.domain.state_machine import Status

TIMELINE_LIMIT = 10
CLOSED_STATUSES = (Status.CLOSED.value, Status.REJECTED.value)
SKIPPED_ACTIONS = ("promises_created", "escalation_triggered")

STATUS_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "draft": "Draft",
        "submitted": "Submitted",
        "triaged": "Triaged",
        "assigned": "Assigned",
        "in_progress": "In progress",
        "awaiting_info": "Waiting for your information",
        "resolved_pending_confirmation": "Resolved, awaiting your confirmation",
        "closed": "Closed",
        "escalated": "Escalated",
        "reopened": "Reopened",
        "rejected": "Rejected",
        "flagged_for_review": "Under review",
    },
    "hi": {
        "draft": "मसौदा",
        "submitted": "जमा किया गया",
        "triaged": "प्रारंभिक जाँच",
        "assigned": "अधिकारी को सौंपा गया",
        "in_progress": "कार्रवाई में",
        "awaiting_info": "आपकी जानकारी की प्रतीक्षा है",
        "resolved_pending_confirmation": "समाधान हुआ, आपकी पुष्टि बाकी",
        "closed": "बंद",
        "escalated": "उच्च स्तर पर",
        "reopened": "फिर से खोला गया",
        "rejected": "अस्वीकृत",
        "flagged_for_review": "समीक्षा में",
    },
    "mr": {
        "draft": "मसुदा",
        "submitted": "सादर केली",
        "triaged": "प्राथमिक तपासणी",
        "assigned": "अधिकाऱ्याकडे सोपवली",
        "in_progress": "कार्यवाहीत",
        "awaiting_info": "तुमच्या माहितीची प्रतीक्षा आहे",
        "resolved_pending_confirmation": "निराकरण झाले, तुमच्या पुष्टीची प्रतीक्षा",
        "closed": "बंद",
        "escalated": "वरिष्ठ स्तरावर",
        "reopened": "पुन्हा उघडली",
        "rejected": "नाकारली",
        "flagged_for_review": "पुनरावलोकनात",
    },
}

GENERIC_CATEGORY = {
    "en": "Sensitive complaint",
    "hi": "संवेदनशील शिकायत",
    "mr": "संवेदनशील तक्रार",
}

ACTION_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "review_decision": "Review completed",
        "resolution_confirmed": "Resolution confirmed",
        "resolution_disputed": "Resolution disputed",
        "citizen_message": "Information added",
        "staff_reply": "Reply from department",
        "department_changed": "Department changed",
        "promise_kept": "Promise kept",
        "promise_broken": "Promise missed",
        "update": "Update",
    },
    "hi": {
        "review_decision": "समीक्षा पूरी हुई",
        "resolution_confirmed": "समाधान की पुष्टि हुई",
        "resolution_disputed": "समाधान पर सवाल उठाया गया",
        "citizen_message": "जानकारी जोड़ी गई",
        "staff_reply": "विभाग से उत्तर",
        "department_changed": "विभाग बदला गया",
        "promise_kept": "वादा निभाया गया",
        "promise_broken": "वादा चूक गया",
        "update": "अपडेट",
    },
    "mr": {
        "review_decision": "पुनरावलोकन पूर्ण झाले",
        "resolution_confirmed": "निराकरणाची पुष्टी झाली",
        "resolution_disputed": "निराकरणावर आक्षेप घेतला",
        "citizen_message": "माहिती जोडली",
        "staff_reply": "विभागाकडून उत्तर",
        "department_changed": "विभाग बदलला",
        "promise_kept": "वचन पाळले",
        "promise_broken": "वचन चुकले",
        "update": "अद्ययावत",
    },
}

ESCALATION_LABELS: dict[str, dict[str, str]] = {
    "en": {
        "supervisor": "Escalated to supervisor",
        "senior": "Escalated to senior officer",
        "human": "Human intervention required",
    },
    "hi": {
        "supervisor": "पर्यवेक्षक के पास भेजा गया",
        "senior": "वरिष्ठ अधिकारी के पास भेजा गया",
        "human": "मानवीय हस्तक्षेप आवश्यक",
    },
    "mr": {
        "supervisor": "पर्यवेक्षकाकडे पाठवले",
        "senior": "वरिष्ठ अधिकाऱ्याकडे पाठवले",
        "human": "मानवी हस्तक्षेप आवश्यक",
    },
}


@dataclass(frozen=True)
class PromiseEntry:
    kind: str
    text: str
    due_at: datetime
    status: str


@dataclass(frozen=True)
class TimelineEntry:
    at: datetime
    label: str


@dataclass(frozen=True)
class MyComplaintView:
    public_id: str
    status: str
    status_label: str
    category_label: str | None
    filed_at: datetime
    last_update_at: datetime


@dataclass(frozen=True)
class ComplaintDetailView:
    public_id: str
    status: str
    status_label: str
    category_label: str | None
    department_name: str | None
    filed_at: datetime
    last_update_at: datetime
    sla_due_at: datetime | None
    assigned: bool
    promises: list[PromiseEntry]
    timeline: list[TimelineEntry]
    sealed: bool
    escalation_level: int
    escalation_due_at: datetime | None
    human_intervention_required: bool


def resolve_language(header: str | None, preferred: str | None) -> str:
    """First supported language in Accept-Language, else the citizen preference."""
    if header:
        for part in header.split(","):
            tag = part.split(";", 1)[0].strip().lower().split("-", 1)[0]
            if tag in STATUS_LABELS:
                return tag
    return preferred if preferred in STATUS_LABELS else "en"


async def preferred_language(db: AsyncSession, citizen_id: str) -> str | None:
    value = await db.scalar(
        select(Citizen.preferred_language).where(Citizen.citizen_id == citizen_id)
    )
    return value or None


def is_sealed(complaint: Complaint) -> bool:
    return bool(complaint.sensitive or complaint.identity_hidden)


def sealed_evidence_verdict() -> str:
    """Verdict for sealed/identity-hidden cases: no model call is made."""
    return "INSUFFICIENT_EVIDENCE"


def category_label(category: Category | None, *, sealed: bool, language: str) -> str | None:
    if category is None:
        return None
    if sealed:
        return GENERIC_CATEGORY.get(language, GENERIC_CATEGORY["en"])
    if category.subcategory:
        return f"{category.category} - {category.subcategory}"
    return category.category


def timeline_label(event: ComplaintEvent, language: str) -> str:
    if event.action == "status_changed" and event.to_status:
        labels = STATUS_LABELS.get(language, STATUS_LABELS["en"])
        label = labels.get(event.to_status)
        if label:
            return label
    actions = ACTION_LABELS.get(language, ACTION_LABELS["en"])
    return actions.get(event.action, actions["update"])


def escalation_label(event: EscalationEvent, language: str) -> str:
    labels = ESCALATION_LABELS.get(language, ESCALATION_LABELS["en"])
    if event.level_to == 1:
        return labels["supervisor"]
    if event.level_to == 2:
        return labels["senior"]
    return labels["human"]


def encode_cursor(complaint: Complaint) -> str:
    raw = f"{complaint.filed_at.astimezone(UTC).isoformat()}|{complaint.complaint_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        stamp, separator, complaint_id = raw.partition("|")
        if not separator or not complaint_id:
            raise ValueError
        filed_at = datetime.fromisoformat(stamp)
        if filed_at.tzinfo is None:
            raise ValueError
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise AppError(ErrorCode.VALIDATION_ERROR, "Invalid cursor.") from None
    return filed_at.astimezone(UTC), complaint_id


async def _last_updates(db: AsyncSession, complaint_ids: list[str]) -> dict[str, datetime]:
    if not complaint_ids:
        return {}
    rows = await db.execute(
        select(ComplaintEvent.complaint_id, func.max(ComplaintEvent.created_at))
        .where(ComplaintEvent.complaint_id.in_(complaint_ids))
        .group_by(ComplaintEvent.complaint_id)
    )
    return {
        complaint_id: latest
        for complaint_id, latest in rows.all()
        if complaint_id is not None and latest is not None
    }


async def list_own_complaints(
    db: AsyncSession,
    *,
    citizen_id: str,
    language: str,
    status_filter: str = "all",
    limit: int = 10,
    cursor: str | None = None,
) -> tuple[list[MyComplaintView], str | None]:
    """The caller's own complaints, newest first, with a stable cursor."""
    query = (
        select(Complaint, Category)
        .outerjoin(Category, Category.category_id == Complaint.category_id)
        .where(Complaint.citizen_id == citizen_id)
        .order_by(Complaint.filed_at.desc(), Complaint.complaint_id.desc())
        .limit(limit + 1)
    )
    if status_filter == "open":
        query = query.where(Complaint.status.not_in(CLOSED_STATUSES))
    elif status_filter == "closed":
        query = query.where(Complaint.status.in_(CLOSED_STATUSES))
    if cursor:
        filed_at, complaint_id = decode_cursor(cursor)
        query = query.where(
            tuple_(Complaint.filed_at, Complaint.complaint_id) < (filed_at, complaint_id)
        )

    rows = (await db.execute(query)).all()
    page = rows[:limit]
    latest = await _last_updates(db, [complaint.complaint_id for complaint, _ in page])
    labels = STATUS_LABELS.get(language, STATUS_LABELS["en"])
    items: list[MyComplaintView] = []
    for complaint, category in page:
        sealed = is_sealed(complaint)
        updated = max(
            complaint.status_changed_at,
            latest.get(complaint.complaint_id, complaint.status_changed_at),
        )
        items.append(
            MyComplaintView(
                public_id=complaint.public_id,
                status=complaint.status,
                status_label=labels.get(complaint.status, complaint.status),
                category_label=category_label(category, sealed=sealed, language=language),
                filed_at=complaint.filed_at,
                last_update_at=updated,
            )
        )
    next_cursor = encode_cursor(page[-1][0]) if len(rows) > limit else None
    return items, next_cursor


async def _can_read(db: AsyncSession, complaint: Complaint, principal: Principal) -> bool:
    if principal.role == "admin":
        return True
    if principal.role == "officer":
        if complaint.department_id in principal.department_ids:
            return True
        # A task-assigned officer may read the complaint masked, even out of department.
        has_task = await db.scalar(
            select(WorkOrder.id)
            .where(
                WorkOrder.complaint_id == complaint.complaint_id,
                WorkOrder.assignee_staff_id == principal.subject_id,
            )
            .limit(1)
        )
        return has_task is not None
    if principal.role == "citizen":
        return complaint.citizen_id == principal.subject_id
    return False


async def complaint_detail_for_actor(
    db: AsyncSession,
    *,
    public_id: str,
    principal: Principal,
    language: str,
    allow_staff: bool = True,
) -> ComplaintDetailView | None:
    """Load one complaint if the caller may read it, else None (never leak existence)."""
    row = (
        await db.execute(
            select(Complaint, Category, Department)
            .outerjoin(Category, Category.category_id == Complaint.category_id)
            .outerjoin(Department, Department.department_id == Complaint.department_id)
            .where(Complaint.public_id == public_id)
        )
    ).first()
    if row is None:
        return None
    complaint, category, department = row
    if not await _can_read(db, complaint, principal):
        return None
    if not allow_staff and principal.role != "citizen":
        return None

    sealed = is_sealed(complaint)
    promises = list(
        await db.scalars(
            select(Promise)
            .where(Promise.complaint_id == complaint.complaint_id)
            .order_by(Promise.seq)
        )
    )
    events = list(
        await db.scalars(
            select(ComplaintEvent)
            .where(
                ComplaintEvent.complaint_id == complaint.complaint_id,
                ComplaintEvent.action.not_in(SKIPPED_ACTIONS),
            )
            .order_by(ComplaintEvent.event_id.desc())
            .limit(TIMELINE_LIMIT)
        )
    )
    escalation_events = list(
        await db.scalars(
            select(EscalationEvent)
            .where(EscalationEvent.complaint_id == complaint.complaint_id)
            .order_by(EscalationEvent.created_at.desc())
            .limit(TIMELINE_LIMIT)
        )
    )
    latest_event = await db.scalar(
        select(func.max(ComplaintEvent.created_at)).where(
            ComplaintEvent.complaint_id == complaint.complaint_id
        )
    )
    latest_escalation = await db.scalar(
        select(func.max(EscalationEvent.created_at)).where(
            EscalationEvent.complaint_id == complaint.complaint_id
        )
    )
    last_update = max(
        complaint.status_changed_at,
        latest_event or complaint.status_changed_at,
        latest_escalation or complaint.status_changed_at,
    )
    timeline: list[tuple[datetime, str]] = [
        (event.created_at, timeline_label(event, language)) for event in events
    ] + [(event.created_at, escalation_label(event, language)) for event in escalation_events]
    timeline.sort(key=lambda item: item[0], reverse=True)
    labels = STATUS_LABELS.get(language, STATUS_LABELS["en"])
    return ComplaintDetailView(
        public_id=complaint.public_id,
        status=complaint.status,
        status_label=labels.get(complaint.status, complaint.status),
        category_label=category_label(category, sealed=sealed, language=language),
        department_name=department.name if department else None,
        filed_at=complaint.filed_at,
        last_update_at=last_update,
        sla_due_at=complaint.sla_due_at,
        assigned=complaint.assigned_staff_id is not None,
        promises=[
            PromiseEntry(kind=p.kind, text=p.text, due_at=p.due_at, status=p.status)
            for p in promises
        ],
        timeline=[TimelineEntry(at=at, label=label) for at, label in timeline[:TIMELINE_LIMIT]],
        sealed=sealed,
        escalation_level=int(complaint.escalation_level or 0),
        escalation_due_at=complaint.escalation_due_at,
        human_intervention_required=bool(complaint.human_intervention_required),
    )
