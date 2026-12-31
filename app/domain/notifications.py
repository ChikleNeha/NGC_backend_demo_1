"""Localized notification templates and outbox topic handlers (spec 14.6, 15.2).

Messages come from fixed templates in the citizen's language, never from an LLM.
Every message is IDs only: no complaint text, no names, no addresses. A discreet
message holds only the complaint number and a prompt to sign in.

Handlers run inside the caller's transaction and add `notifications` rows with
deterministic ids derived from the outbox id, so running one twice neither creates
nor sends the same message again.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.crypto import CROCKFORD
from app.db.models import (
    Complaint,
    Notification,
    Outbox,
    StaffDepartment,
    StaffUser,
)
from app.domain.audit import Detail, append_event

TOPIC_SUBMITTED = "notification.complaint_submitted"
TOPIC_PROMISE_BROKEN = "notification.promise_broken"
TOPIC_INFORMATION_REQUEST = "notification.information_request"
TOPIC_ESCALATED_CITIZEN = "notification.complaint_escalated"
TOPIC_ESCALATION_OWNER = "notification.escalation_owner"
TOPIC_ADMIN_ESCALATION_HUMAN = "admin_alert.escalation_human_intervention"
TOPIC_ADMIN_ESCALATION_ASSIGNMENT = "admin_alert.escalation_assignment_missing"
TOPIC_DEPARTMENT_REASSIGNED = "department.reassigned"
TOPIC_SLA_BREACH_RISK = "notification.sla_breach_risk"
TOPIC_TASK_LOOP_OWNER = "notification.task_loop_owner"
TOPIC_ADMIN_TASK_LOOP_SENIOR = "admin_alert.task_loop_senior_missing"
TOPIC_OUTBOX_DEAD = "admin_alert.outbox_dead"
TOPIC_CONFIRMATION_REMINDER = "notification.confirmation_reminder"
TOPIC_REPLY_REMINDER = "notification.reply_reminder"
TOPIC_ADMIN_SILENT_URGENT = "admin_alert.silent_citizen_urgent"
TOPIC_FIX_WATCH_RECURRENCE = "notification.fix_watch_recurrence"
TOPIC_STAFF_REPLY = "notification.staff_reply"
TOPIC_STAFF_ROLE_CHANGED = "notification.staff_role_changed"
TOPIC_STAFF_ACTIVATION_CHANGED = "notification.staff_activation_changed"

CITIZEN_TEMPLATES: dict[str, dict[str, str]] = {
    "complaint_submitted": {
        "en": "Your complaint {public_id} has been received. Sign in to track it.",
        "mr": "तुमची तक्रार {public_id} प्राप्त झाली आहे. तिचा मागोवा घेण्यासाठी साइन इन करा.",
        "hi": "आपकी शिकायत {public_id} प्राप्त हो गई है। उसे ट्रैक करने के लिए साइन इन करें।",
    },
    "promise_broken": {
        "en": "We missed a promise on complaint {public_id}. Sign in to see what happens next.",
        "mr": "तक्रार {public_id} वरील एक वचन आम्ही पाळू शकलो नाही. पुढील माहितीसाठी साइन इन करा.",
        "hi": "शिकायत {public_id} से जुड़ा एक वादा हम निभा नहीं सके। आगे की जानकारी के लिए साइन इन करें।",
    },
    "information_request": {
        "en": "Complaint {public_id} needs more information. Sign in to respond.",
        "mr": "तक्रार {public_id} साठी अधिक माहिती आवश्यक आहे. उत्तर देण्यासाठी साइन इन करा.",
        "hi": "शिकायत {public_id} के लिए अधिक जानकारी चाहिए। उत्तर देने के लिए साइन इन करें।",
    },
    "complaint_escalated": {
        "en": "Complaint {public_id} has been escalated for review. Sign in to see updates.",
        "mr": "तक्रार {public_id} वरिष्ठ पुनरावलोकनासाठी पाठवली आहे. अपडेट पाहण्यासाठी साइन इन करा.",
        "hi": "शिकायत {public_id} समीक्षा के लिए उच्च स्तर पर भेजी गई है। अपडेट देखने के लिए साइन इन करें।",
    },
    "confirmation_reminder": {
        "en": "Is complaint {public_id} fixed? Sign in to confirm.",
        "mr": "तक्रार {public_id} दुरुस्त झाली आहे का? पुष्टी करण्यासाठी साइन इन करा.",
        "hi": "क्या शिकायत {public_id} ठीक हो गई? पुष्टि के लिए साइन इन करें।",
    },
    "reply_reminder": {
        "en": "Reminder about complaint {public_id}: sign in to confirm if it is fixed.",
        "mr": "तक्रार {public_id} बद्दल स्मरण: ती दुरुस्त झाली आहे का याची पुष्टी करण्यासाठी साइन इन करा.",
        "hi": "शिकायत {public_id} के बारे में याद दिलाना: क्या वह ठीक हो गई है, पुष्टि के लिए साइन इन करें।",
    },
    "staff_reply": {
        "en": "The department replied to complaint {public_id}. Sign in to read it.",
        "mr": "विभागाने तक्रार {public_id} वर उत्तर दिले आहे. ते वाचण्यासाठी साइन इन करा.",
        "hi": "विभाग ने शिकायत {public_id} का उत्तर दिया है। उसे पढ़ने के लिए साइन इन करें।",
    },
}

# Discreet messages say only the complaint number and ask the citizen to sign in.
DISCREET_TEMPLATES: dict[str, str] = {
    "en": "Complaint {public_id}. Sign in to view updates.",
    "mr": "तक्रार {public_id}. अपडेट पाहण्यासाठी साइन इन करा.",
    "hi": "शिकायत {public_id}. अपडेट देखने के लिए साइन इन करें।",
}

STAFF_TEMPLATES: dict[str, str] = {
    TOPIC_DEPARTMENT_REASSIGNED: (
        "Complaint {reference} has been moved to your department. Sign in to view it."
    ),
    TOPIC_SLA_BREACH_RISK: (
        "Complaint {reference} is at high risk of missing its deadline. Sign in to review it."
    ),
    "admin_alert.no_officer": (
        "Admin alert: complaint {reference} has no available officer. Sign in to review."
    ),
    "admin_alert.no_triage_officer": (
        "Admin alert: complaint {reference} is waiting for triage with no active triage officer."
        " Sign in to review."
    ),
    "admin_alert.no_triage_reveal": (
        "Admin alert: sealed complaint {reference} is waiting for triage and no officer can"
        " reveal it. Sign in to review."
    ),
    "admin_alert.promise_broken": (
        "Admin alert: a promise on complaint {reference} was missed and could not be escalated"
        " automatically. Sign in to review."
    ),
    TOPIC_ADMIN_ESCALATION_HUMAN: (
        "Admin alert: complaint {reference} requires human intervention after escalation."
        " Sign in to review."
    ),
    TOPIC_ADMIN_ESCALATION_ASSIGNMENT: (
        "Admin alert: complaint {reference} has no escalation assignment for the required level."
        " Sign in to review."
    ),
    TOPIC_ESCALATION_OWNER: (
        "Complaint {reference} has been escalated to you. Sign in to review it."
    ),
    "admin_alert.assistant_escalation": (
        "Admin alert: a citizen asked for a person on conversation {reference}. Sign in to review."
    ),
    TOPIC_OUTBOX_DEAD: (
        "Admin alert: queued event {outbox_id} for topic {topic} could not be delivered."
        " Sign in to review."
    ),
    TOPIC_FIX_WATCH_RECURRENCE: (
        "Recurrence risk: complaint {reference} matches an earlier closed complaint in the"
        " same category and locality. Sign in to review it."
    ),
    TOPIC_ADMIN_SILENT_URGENT: (
        "Admin alert: complaint {reference} is still awaiting citizen confirmation and"
        " needs human review. Sign in to review."
    ),
    TOPIC_TASK_LOOP_OWNER: (
        "A task on complaint {reference} was blocked from looping and assigned to you."
        " Sign in to review it."
    ),
    TOPIC_ADMIN_TASK_LOOP_SENIOR: (
        "Admin alert: a blocked task loop on complaint {reference} had no senior officer"
        " assignment; an active officer was assigned. Sign in to review."
    ),
    TOPIC_STAFF_ROLE_CHANGED: (
        "Staff account {reference} had a role change. Sign in to review the audit log."
    ),
    TOPIC_STAFF_ACTIVATION_CHANGED: (
        "Staff account {reference} had an activation change. Sign in to review the audit log."
    ),
}


class UnhandledTopicError(Exception):
    """No consumer exists for this outbox topic. The row must go dead, never sent."""

    def __init__(self, topic: str) -> None:
        super().__init__(topic)
        self.topic = topic


class NotificationDeliveryError(Exception):
    """The adapter failed. Its cause is never stored or chained, to keep data out of errors."""


class NotificationSender(Protocol):
    async def send(self, notification: Notification) -> str:
        """Deliver one rendered message and return an opaque provider reference."""
        ...


class NoopSender:
    """Local adapter: no provider is built, so delivery is recorded and acknowledged."""

    async def send(self, notification: Notification) -> str:
        return f"noop:{notification.notification_id}"


def stable_ulid(*parts: str) -> str:
    """A deterministic ULID-shaped id from stable parts, for idempotent writes."""
    digest = sha256("\x00".join(parts).encode()).digest()
    value = int.from_bytes(digest[:16], "big")
    return "".join(CROCKFORD[(value >> shift) & 31] for shift in range(125, -1, -5))


def notification_id_for(outbox_id: str, recipient_id: str) -> str:
    return stable_ulid("notification", outbox_id, recipient_id)


def render_citizen(template_key: str, language: str, public_id: str, *, discreet: bool) -> str:
    if template_key not in CITIZEN_TEMPLATES:
        raise ValueError(f"unknown citizen template: {template_key}")
    if discreet:
        return DISCREET_TEMPLATES.get(language, DISCREET_TEMPLATES["en"]).format(
            public_id=public_id
        )
    table = CITIZEN_TEMPLATES[template_key]
    return table.get(language, table["en"]).format(public_id=public_id)


def render_staff(template_key: str, *, reference: str, outbox_id: str, topic: str) -> str:
    template = STAFF_TEMPLATES.get(template_key)
    if template is None:
        raise ValueError(f"unknown staff template: {template_key}")
    return template.format(reference=reference, outbox_id=outbox_id, topic=topic)


@dataclass(frozen=True)
class PlannedNotification:
    recipient_id: str
    language: str
    discreet: int
    body: str


async def _deliver(
    db: AsyncSession,
    *,
    outbox_id: str,
    recipient_type: str,
    channel: str,
    template_key: str,
    complaint_id: str | None,
    planned: Sequence[PlannedNotification],
    sender: NotificationSender,
) -> int:
    """Insert + send only what is not there yet. The caller owns the transaction."""
    rows: list[Notification] = []
    for item in planned:
        notification_id = notification_id_for(outbox_id, item.recipient_id)
        if await db.get(Notification, notification_id) is not None:
            continue  # already created (and sent) by an earlier run of this outbox row
        row = Notification(
            notification_id=notification_id,
            complaint_id=complaint_id,
            channel=channel,
            recipient_type=recipient_type,
            recipient_id=item.recipient_id,
            template_key=template_key,
            language=item.language,
            discreet=item.discreet,
            body=item.body,
            status="queued",
            attempts=0,
        )
        db.add(row)
        rows.append(row)
    await db.flush()

    sent = 0
    for row in rows:
        row.attempts = 1
        try:
            row.provider_ref = await sender.send(row)
        except Exception:
            row.status = "failed"
            row.error = "sender_error"  # never the exception text: it could hold the body
            raise NotificationDeliveryError() from None
        row.status = "sent"
        row.sent_at = datetime.now(UTC)
        sent += 1
    await db.flush()
    return sent


async def _complaint(db: AsyncSession, payload: Mapping[str, Any]) -> Complaint:
    complaint_id = payload.get("complaint_id")
    complaint = await db.get(Complaint, complaint_id) if isinstance(complaint_id, str) else None
    if complaint is None:
        raise ValueError("outbox payload has no known complaint_id")
    return complaint


async def _notify_citizen(
    db: AsyncSession,
    row: Outbox,
    *,
    template_key: str,
    sender: NotificationSender,
) -> int:
    complaint = await _complaint(db, row.payload)
    if complaint.citizen_id is None:
        return 0  # nothing to send to; the event is still handled
    discreet = bool(complaint.discreet_messages)
    planned = [
        PlannedNotification(
            recipient_id=complaint.citizen_id,
            language=complaint.language,
            discreet=int(discreet),
            body=render_citizen(
                template_key, complaint.language, complaint.public_id, discreet=discreet
            ),
        )
    ]
    return await _deliver(
        db,
        outbox_id=row.id,
        recipient_type="citizen",
        channel="sms",
        template_key=template_key,
        complaint_id=complaint.complaint_id,
        planned=planned,
        sender=sender,
    )


async def _notify_department(db: AsyncSession, row: Outbox, *, sender: NotificationSender) -> int:
    department_id = row.payload.get("department_id")
    if not isinstance(department_id, str):
        raise ValueError("outbox payload has no department_id")
    reference = "-"
    complaint_id = row.payload.get("complaint_id")
    if isinstance(complaint_id, str):
        complaint = await db.get(Complaint, complaint_id)
        if complaint is not None:
            reference = complaint.public_id
    officers = list(
        await db.scalars(
            select(StaffUser.staff_id)
            .join(StaffDepartment, StaffDepartment.staff_id == StaffUser.staff_id)
            .where(
                StaffDepartment.department_id == department_id,
                StaffUser.role == "officer",
                StaffUser.active == 1,
            )
            .order_by(StaffUser.staff_id)
        )
    )
    body = render_staff(
        TOPIC_DEPARTMENT_REASSIGNED,
        reference=reference,
        outbox_id=row.id,
        topic=row.topic,
    )
    planned = [
        PlannedNotification(recipient_id=officer, language="en", discreet=0, body=body)
        for officer in officers
    ]
    return await _deliver(
        db,
        outbox_id=row.id,
        recipient_type="staff",
        channel="email",
        template_key=TOPIC_DEPARTMENT_REASSIGNED,
        complaint_id=complaint_id if isinstance(complaint_id, str) else None,
        planned=planned,
        sender=sender,
    )


async def _notify_department_sla_risk(
    db: AsyncSession, row: Outbox, *, sender: NotificationSender
) -> int:
    department_id = row.payload.get("department_id")
    if not isinstance(department_id, str):
        raise ValueError("outbox payload has no department_id")
    reference = "-"
    complaint_id = row.payload.get("complaint_id")
    if isinstance(complaint_id, str):
        complaint = await db.get(Complaint, complaint_id)
        if complaint is not None:
            reference = complaint.public_id
    officers = list(
        await db.scalars(
            select(StaffUser.staff_id)
            .join(StaffDepartment, StaffDepartment.staff_id == StaffUser.staff_id)
            .where(
                StaffDepartment.department_id == department_id,
                StaffUser.role == "officer",
                StaffUser.active == 1,
            )
            .order_by(StaffUser.staff_id)
        )
    )
    body = render_staff(
        TOPIC_SLA_BREACH_RISK,
        reference=reference,
        outbox_id=row.id,
        topic=row.topic,
    )
    planned = [
        PlannedNotification(recipient_id=officer, language="en", discreet=0, body=body)
        for officer in officers
    ]
    return await _deliver(
        db,
        outbox_id=row.id,
        recipient_type="staff",
        channel="email",
        template_key=TOPIC_SLA_BREACH_RISK,
        complaint_id=complaint_id if isinstance(complaint_id, str) else None,
        planned=planned,
        sender=sender,
    )


async def _notify_escalation_owner(
    db: AsyncSession, row: Outbox, *, sender: NotificationSender
) -> int:
    owner_id = row.payload.get("owner_staff_id")
    if not isinstance(owner_id, str):
        return 0
    reference = "-"
    complaint_id = row.payload.get("complaint_id")
    if isinstance(complaint_id, str):
        complaint = await db.get(Complaint, complaint_id)
        if complaint is not None:
            reference = complaint.public_id
    body = render_staff(
        TOPIC_ESCALATION_OWNER,
        reference=reference,
        outbox_id=row.id,
        topic=row.topic,
    )
    planned = [PlannedNotification(recipient_id=owner_id, language="en", discreet=0, body=body)]
    return await _deliver(
        db,
        outbox_id=row.id,
        recipient_type="staff",
        channel="email",
        template_key=TOPIC_ESCALATION_OWNER,
        complaint_id=complaint_id if isinstance(complaint_id, str) else None,
        planned=planned,
        sender=sender,
    )


async def _notify_fix_watch_officer(
    db: AsyncSession, row: Outbox, *, sender: NotificationSender
) -> int:
    complaint = await _complaint(db, row.payload)
    recipients: list[str] = []
    if complaint.assigned_staff_id:
        staff = await db.get(StaffUser, complaint.assigned_staff_id)
        if staff is not None and staff.active == 1 and staff.role == "officer":
            recipients.append(staff.staff_id)
    if not recipients and complaint.department_id:
        recipients = list(
            await db.scalars(
                select(StaffUser.staff_id)
                .join(StaffDepartment, StaffDepartment.staff_id == StaffUser.staff_id)
                .where(
                    StaffDepartment.department_id == complaint.department_id,
                    StaffUser.role == "officer",
                    StaffUser.active == 1,
                )
                .order_by(StaffUser.staff_id)
            )
        )
    body = render_staff(
        TOPIC_FIX_WATCH_RECURRENCE,
        reference=complaint.public_id,
        outbox_id=row.id,
        topic=row.topic,
    )
    planned = [
        PlannedNotification(recipient_id=officer, language="en", discreet=0, body=body)
        for officer in recipients
    ]
    return await _deliver(
        db,
        outbox_id=row.id,
        recipient_type="staff",
        channel="email",
        template_key=TOPIC_FIX_WATCH_RECURRENCE,
        complaint_id=complaint.complaint_id,
        planned=planned,
        sender=sender,
    )


async def _notify_task_loop_owner(
    db: AsyncSession, row: Outbox, *, sender: NotificationSender
) -> int:
    owner_id = row.payload.get("owner_staff_id")
    if not isinstance(owner_id, str):
        return 0
    reference = "-"
    complaint_id = row.payload.get("complaint_id")
    if isinstance(complaint_id, str):
        complaint = await db.get(Complaint, complaint_id)
        if complaint is not None:
            reference = complaint.public_id
    body = render_staff(
        TOPIC_TASK_LOOP_OWNER,
        reference=reference,
        outbox_id=row.id,
        topic=row.topic,
    )
    planned = [PlannedNotification(recipient_id=owner_id, language="en", discreet=0, body=body)]
    return await _deliver(
        db,
        outbox_id=row.id,
        recipient_type="staff",
        channel="email",
        template_key=TOPIC_TASK_LOOP_OWNER,
        complaint_id=complaint_id if isinstance(complaint_id, str) else None,
        planned=planned,
        sender=sender,
    )


async def _notify_admins_staff_change(
    db: AsyncSession, row: Outbox, *, sender: NotificationSender
) -> int:
    staff_id = row.payload.get("staff_id")
    reference = staff_id if isinstance(staff_id, str) else "-"
    admins = list(
        await db.scalars(
            select(StaffUser.staff_id)
            .where(StaffUser.role == "admin", StaffUser.active == 1)
            .order_by(StaffUser.staff_id)
        )
    )
    body = render_staff(row.topic, reference=reference, outbox_id=row.id, topic=row.topic)
    planned = [
        PlannedNotification(recipient_id=admin, language="en", discreet=0, body=body)
        for admin in admins
    ]
    return await _deliver(
        db,
        outbox_id=row.id,
        recipient_type="staff",
        channel="email",
        template_key=row.topic,
        complaint_id=None,
        planned=planned,
        sender=sender,
    )


def _detail_of(payload: Mapping[str, Any]) -> dict[str, str | int | bool | None]:
    return {k: v for k, v in payload.items() if isinstance(v, str | int | bool) or v is None}


async def raise_admin_alert(
    db: AsyncSession,
    *,
    outbox_id: str,
    alert_key: str,
    detail: Detail,
    reference: str = "-",
    topic: str | None = None,
    sender: NotificationSender | None = None,
) -> int:
    """Audit an admin alert on the system chain and message every active admin."""
    if alert_key not in STAFF_TEMPLATES or alert_key == TOPIC_DEPARTMENT_REASSIGNED:
        raise ValueError(f"unknown admin alert: {alert_key}")
    await append_event(
        db,
        complaint_id=None,
        actor_type="system",
        action=alert_key,
        detail={"outbox_id": outbox_id, **detail},
    )
    admins = list(
        await db.scalars(
            select(StaffUser.staff_id)
            .where(StaffUser.role == "admin", StaffUser.active == 1)
            .order_by(StaffUser.staff_id)
        )
    )
    body = render_staff(
        alert_key, reference=reference, outbox_id=outbox_id, topic=topic or alert_key
    )
    planned = [
        PlannedNotification(recipient_id=admin, language="en", discreet=0, body=body)
        for admin in admins
    ]
    return await _deliver(
        db,
        outbox_id=outbox_id,
        recipient_type="staff",
        channel="email",
        template_key=alert_key,
        complaint_id=None,
        planned=planned,
        sender=sender or NoopSender(),
    )


async def _handle_admin_alert(db: AsyncSession, row: Outbox, *, sender: NotificationSender) -> int:
    if row.topic not in STAFF_TEMPLATES or row.topic == TOPIC_DEPARTMENT_REASSIGNED:
        raise UnhandledTopicError(row.topic)
    reference = "-"
    complaint_id = row.payload.get("complaint_id")
    if isinstance(complaint_id, str):
        complaint = await db.get(Complaint, complaint_id)
        reference = complaint.public_id if complaint is not None else complaint_id
    detail: Detail = _detail_of(row.payload)
    return await raise_admin_alert(
        db,
        outbox_id=row.id,
        alert_key=row.topic,
        detail=detail,
        reference=reference,
        sender=sender,
    )


async def alert_dead_outbox(
    db: AsyncSession, row: Outbox, *, sender: NotificationSender | None = None
) -> int:
    """Called in the same transaction that marks a row dead. Never writes another outbox row."""
    return await raise_admin_alert(
        db,
        outbox_id=row.id,
        alert_key=TOPIC_OUTBOX_DEAD,
        detail={"topic": row.topic, "attempts": row.attempts},
        topic=row.topic,
        sender=sender,
    )


async def handle_outbox_topic(
    db: AsyncSession, row: Outbox, *, sender: NotificationSender | None = None
) -> int:
    """Handle one claimed outbox row. Raises UnhandledTopicError for topics with no consumer."""
    adapter = sender or NoopSender()
    if row.topic.startswith("admin_alert."):
        return await _handle_admin_alert(db, row, sender=adapter)
    if row.topic == TOPIC_SUBMITTED:
        return await _notify_citizen(db, row, template_key="complaint_submitted", sender=adapter)
    if row.topic == TOPIC_PROMISE_BROKEN:
        return await _notify_citizen(db, row, template_key="promise_broken", sender=adapter)
    if row.topic == TOPIC_INFORMATION_REQUEST:
        return await _notify_citizen(db, row, template_key="information_request", sender=adapter)
    if row.topic == TOPIC_ESCALATED_CITIZEN:
        return await _notify_citizen(db, row, template_key="complaint_escalated", sender=adapter)
    if row.topic == TOPIC_CONFIRMATION_REMINDER:
        return await _notify_citizen(db, row, template_key="confirmation_reminder", sender=adapter)
    if row.topic == TOPIC_REPLY_REMINDER:
        return await _notify_citizen(db, row, template_key="reply_reminder", sender=adapter)
    if row.topic == TOPIC_STAFF_REPLY:
        return await _notify_citizen(db, row, template_key="staff_reply", sender=adapter)
    if row.topic in (TOPIC_STAFF_ROLE_CHANGED, TOPIC_STAFF_ACTIVATION_CHANGED):
        return await _notify_admins_staff_change(db, row, sender=adapter)
    if row.topic == TOPIC_FIX_WATCH_RECURRENCE:
        return await _notify_fix_watch_officer(db, row, sender=adapter)
    if row.topic == TOPIC_ESCALATION_OWNER:
        return await _notify_escalation_owner(db, row, sender=adapter)
    if row.topic == TOPIC_TASK_LOOP_OWNER:
        return await _notify_task_loop_owner(db, row, sender=adapter)
    if row.topic == TOPIC_DEPARTMENT_REASSIGNED:
        return await _notify_department(db, row, sender=adapter)
    if row.topic == TOPIC_SLA_BREACH_RISK:
        return await _notify_department_sla_risk(db, row, sender=adapter)
    raise UnhandledTopicError(row.topic)
