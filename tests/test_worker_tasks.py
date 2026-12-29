"""M6 worker behaviour against a real Postgres (needs Docker).

Covers the outbox lease, retries and dead rows, every written outbox topic, the
promise watchtower and the retention purge.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.crypto import new_ulid
from app.db.models import (
    Citizen,
    Complaint,
    ComplaintEvent,
    Department,
    IdempotencyKey,
    IntakeSession,
    Notification,
    Outbox,
    Promise,
    StaffDepartment,
    StaffUser,
)
from app.db.session import create_db_engine, create_session_factory
from app.domain.audit import chain_is_intact
from app.domain.notifications import (
    DISCREET_TEMPLATES,
    TOPIC_DEPARTMENT_REASSIGNED,
    TOPIC_OUTBOX_DEAD,
    TOPIC_PROMISE_BROKEN,
    TOPIC_SUBMITTED,
    NotificationDeliveryError,
    alert_dead_outbox,
    handle_outbox_topic,
    stable_ulid,
)
from app.domain.promises import create_promises
from app.domain.retention import purge_expired
from app.domain.watchtower import TOPIC_ADMIN_PROMISE_BROKEN, check_promises
from app.workers.outbox import (
    MAX_ATTEMPTS,
    claim_due,
    deliver_outbox_row,
    sweep_outbox,
)

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
SECRET_TEXT = "No water for three days, call 9800000000"
CLEAN = text(
    "TRUNCATE complaints, complaint_events, promises, notifications, outbox,"
    " intake_sessions, idempotency_keys, citizens, staff_users, staff_departments,"
    " categories, departments, review_items, work_orders, historical_details, feedback,"
    " ingest_jobs CASCADE"
)


@pytest_asyncio.fixture
async def db(migrated_url: str) -> AsyncIterator[Sessions]:
    engine = create_db_engine(SecretStr(migrated_url))
    factory = create_session_factory(engine)
    async with engine.begin() as connection:
        await connection.execute(CLEAN)
    yield factory
    async with engine.begin() as connection:
        await connection.execute(CLEAN)
    await engine.dispose()


# Seeding helpers ---------------------------------------------------------------------


async def add_staff(db: Sessions, role: str, *, active: int = 1, name: str | None = None) -> str:
    staff_id = new_ulid()
    async with db.begin() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=staff_id,
                email_enc=b"x",
                email_key_id="v1",
                role=role,
                active=active,
                name=name,
            )
        )
    return staff_id


async def add_citizen(db: Sessions) -> str:
    citizen_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Citizen(
                citizen_id=citizen_id,
                phone_hash=citizen_id,
                phone_enc=b"x",
                phone_key_id="v1",
                phone_last4="0000",
            )
        )
    return citizen_id


async def add_department(db: Sessions) -> str:
    department_id = new_ulid()
    async with db.begin() as session:
        session.add(Department(department_id=department_id, name="Water"))
    return department_id


async def add_officer_in(db: Sessions, department_id: str, *, active: int = 1) -> str:
    staff_id = await add_staff(db, "officer", active=active)
    async with db.begin() as session:
        session.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
    return staff_id


async def add_complaint(
    db: Sessions,
    *,
    status: str = "in_progress",
    language: str = "en",
    discreet: int = 1,
    filed_at: datetime = NOW,
    promise_sla: int | None = None,
    citizen: bool = True,
) -> tuple[str, str, str | None]:
    complaint_id = new_ulid()
    public_id = f"GRV-{complaint_id[-7:]}"
    citizen_id = await add_citizen(db) if citizen else None
    async with db.begin() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                citizen_id=citizen_id,
                language=language,
                input_mode="text",
                text_original_enc=b"sealed",
                text_key_id="v1",
                text_masked=SECRET_TEXT,
                status=status,
                discreet_messages=discreet,
                filed_at=filed_at,
                status_changed_at=filed_at,
            )
        )
        await session.flush()
        if promise_sla is not None:
            await create_promises(
                session,
                complaint_id=complaint_id,
                language=language,
                filed_at=filed_at,
                sla_days=promise_sla,
            )
    return complaint_id, public_id, citizen_id


async def add_outbox(
    db: Sessions,
    topic: str,
    payload: dict[str, str],
    *,
    available_at: datetime | None = None,
) -> str:
    outbox_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Outbox(
                id=outbox_id,
                topic=topic,
                payload=payload,
                available_at=available_at or NOW - timedelta(seconds=1),
                created_at=NOW - timedelta(seconds=1),
            )
        )
    return outbox_id


async def load_outbox(db: Sessions, outbox_id: str) -> Outbox:
    async with db() as session:
        row = await session.scalar(select(Outbox).where(Outbox.id == outbox_id))
        if row is None:
            raise AssertionError("outbox row missing")
        session.expunge(row)
        return row


async def load_complaint(db: Sessions, complaint_id: str) -> Complaint:
    async with db() as session:
        complaint = await session.get(Complaint, complaint_id)
        if complaint is None:
            raise AssertionError("complaint missing")
        session.expunge(complaint)
        return complaint


async def notifications(db: Sessions) -> list[Notification]:
    async with db() as session:
        rows = await session.scalars(
            select(Notification).order_by(Notification.recipient_id, Notification.notification_id)
        )
        return list(rows)


async def system_events(db: Sessions) -> list[ComplaintEvent]:
    async with db() as session:
        rows = await session.scalars(
            select(ComplaintEvent)
            .where(ComplaintEvent.complaint_id.is_(None))
            .order_by(ComplaintEvent.event_id)
        )
        return list(rows)


async def complaint_events(db: Sessions, complaint_id: str) -> list[ComplaintEvent]:
    async with db() as session:
        rows = await session.scalars(
            select(ComplaintEvent)
            .where(ComplaintEvent.complaint_id == complaint_id)
            .order_by(ComplaintEvent.event_id)
        )
        return list(rows)


async def outbox_rows(db: Sessions) -> list[Outbox]:
    async with db() as session:
        return list(await session.scalars(select(Outbox).order_by(Outbox.created_at, Outbox.id)))


async def count_rows(db: Sessions, model: type[object]) -> int:
    async with db() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


# Outbox sweep, lease and retries -----------------------------------------------------


async def test_sweep_claims_with_a_lease_and_never_publishes_twice_while_leased(
    db: Sessions,
) -> None:
    first = await add_outbox(db, "notification.complaint_submitted", {"complaint_id": "c1"})
    second = await add_outbox(db, "admin_alert.no_officer", {"complaint_id": "c2"})
    published: list[tuple[str, str]] = []

    report = await sweep_outbox(db, lambda i, t: published.append((i, t)), now=NOW)

    assert (report.claimed, report.published, report.failed, report.dead) == (2, 2, 0, 0)
    assert {i for i, _ in published} == {first, second}
    for outbox_id in (first, second):
        row = await load_outbox(db, outbox_id)
        assert row.status == "queued"  # the task marks it sent, not the sweeper
        assert row.attempts == 1
        assert row.lease_until == NOW + timedelta(seconds=60)
        assert row.lease_owner is not None

    # The lease is live: a second sweep (even by another sweeper) claims nothing.
    again: list[tuple[str, str]] = []
    report = await sweep_outbox(db, lambda i, t: again.append((i, t)), now=NOW, owner="other")
    assert (report.claimed, report.published) == (0, 0)
    assert again == []
    assert published.count((first, "notification.complaint_submitted")) == 1

    # Once the lease has expired the row is claimable again (worker crashed).
    report = await sweep_outbox(
        db, lambda i, t: again.append((i, t)), now=NOW + timedelta(seconds=61)
    )
    assert (report.claimed, report.published) == (2, 2)
    assert (await load_outbox(db, first)).attempts == 2


async def test_claim_skips_rows_another_transaction_holds(db: Sessions) -> None:
    outbox_id = await add_outbox(db, "notification.complaint_submitted", {"complaint_id": "c1"})
    published: list[str] = []

    async with db() as holder:
        claimed = await claim_due(holder, now=NOW, owner="holder")
        assert [row.id for row in claimed] == [outbox_id]
        # holder has not committed; another sweeper must skip the locked row.
        report = await sweep_outbox(db, lambda i, t: published.append(i), now=NOW)
        assert report.claimed == 0
        assert published == []
        await holder.rollback()

    report = await sweep_outbox(db, lambda i, t: published.append(i), now=NOW)
    assert (report.claimed, report.published) == (1, 1)


async def test_publish_failures_back_off_then_die_with_exactly_one_alert(db: Sessions) -> None:
    admin = await add_staff(db, "admin")
    await add_staff(db, "admin", active=0)  # inactive admins are not alerted
    outbox_id = await add_outbox(db, "notification.complaint_submitted", {"complaint_id": "c1"})

    def broker_down(outbox_id: str, topic: str) -> None:
        raise RuntimeError("broker down, secret payload " + topic)

    # First failure: attempts=1, delayed by jittered exponential backoff (5-10s).
    report = await sweep_outbox(db, broker_down, now=NOW)
    assert (report.claimed, report.published, report.failed, report.dead) == (1, 0, 1, 0)
    row = await load_outbox(db, outbox_id)
    assert row.status == "failed"
    assert row.attempts == 1
    assert row.lease_until is None and row.lease_owner is None
    assert NOW + timedelta(seconds=5) <= row.available_at <= NOW + timedelta(seconds=10)
    assert await notifications(db) == []

    # Before available_at nothing is claimed.
    early = await sweep_outbox(db, broker_down, now=row.available_at - timedelta(seconds=1))
    assert early.claimed == 0

    # Drive the remaining attempts. The fifth failure marks the row dead.
    moment = NOW
    for _ in range(2, MAX_ATTEMPTS + 1):
        row = await load_outbox(db, outbox_id)
        moment = row.available_at
        report = await sweep_outbox(db, broker_down, now=moment)
        assert report.claimed == 1

    assert report.dead == 1 and report.failed == 0
    dead = await load_outbox(db, outbox_id)
    assert dead.status == "dead"  # kept, never sent
    assert dead.attempts == MAX_ATTEMPTS
    assert dead.lease_until is None

    rows = await notifications(db)
    assert [n.recipient_id for n in rows] == [admin]
    alert = rows[0]
    assert alert.recipient_type == "staff"
    assert alert.template_key == TOPIC_OUTBOX_DEAD
    assert alert.status == "sent"
    assert outbox_id in alert.body and "notification.complaint_submitted" in alert.body
    assert SECRET_TEXT not in alert.body

    events = await system_events(db)
    assert [e.action for e in events] == [TOPIC_OUTBOX_DEAD]
    assert events[0].detail_json is not None
    assert events[0].detail_json["outbox_id"] == outbox_id
    assert events[0].detail_json["attempts"] == MAX_ATTEMPTS
    assert chain_is_intact(events)

    # A dead row is never claimed or alerted again, however often the sweeper runs.
    for _ in range(3):
        report = await sweep_outbox(db, broker_down, now=moment + timedelta(hours=2))
        assert (report.claimed, report.published, report.failed, report.dead) == (0, 0, 0, 0)
    assert len(await notifications(db)) == 1
    assert len(await system_events(db)) == 1
    assert (await load_outbox(db, outbox_id)).status == "dead"


async def test_handler_failure_rolls_back_and_marks_the_row_failed(db: Sessions) -> None:
    complaint_id, _, _ = await add_complaint(db, status="submitted", discreet=0)
    outbox_id = await add_outbox(db, TOPIC_SUBMITTED, {"complaint_id": complaint_id})

    class FailingSender:
        async def send(self, notification: Notification) -> str:
            raise RuntimeError("provider down, body " + notification.body)

    outcome = await deliver_outbox_row(db, outbox_id, now=NOW, sender=FailingSender())

    assert outcome == "failed"
    row = await load_outbox(db, outbox_id)
    assert row.status == "failed"
    assert row.lease_until is None
    assert row.available_at > NOW
    assert await notifications(db) == []  # no half-sent notification survives
    assert SECRET_TEXT not in row.topic


async def test_deliver_skips_a_row_that_is_already_sent_or_dead(db: Sessions) -> None:
    await add_staff(db, "admin")
    sent = await add_outbox(db, TOPIC_SUBMITTED, {"complaint_id": "missing"})
    dead = await add_outbox(db, "webhook.department", {"complaint_id": "c1"})
    async with db.begin() as session:
        row = await session.get(Outbox, sent)
        assert row is not None
        row.status = "sent"
        row = await session.get(Outbox, dead)
        assert row is not None
        row.status = "dead"

    assert await deliver_outbox_row(db, sent, now=NOW) == "skipped"
    assert await deliver_outbox_row(db, dead, now=NOW) == "skipped"
    assert await notifications(db) == []
    assert await system_events(db) == []


# Topics ------------------------------------------------------------------------------


@pytest.mark.parametrize("language", ["en", "mr", "hi"])
async def test_submit_notification_is_localized_and_discreet(db: Sessions, language: str) -> None:
    complaint_id, public_id, citizen_id = await add_complaint(
        db, status="submitted", language=language, discreet=1
    )
    outbox_id = await add_outbox(db, TOPIC_SUBMITTED, {"complaint_id": complaint_id})

    assert await deliver_outbox_row(db, outbox_id, now=NOW) == "sent"

    rows = await notifications(db)
    assert len(rows) == 1
    note = rows[0]
    assert note.template_key == "complaint_submitted"
    assert note.recipient_type == "citizen"
    assert note.recipient_id == citizen_id
    assert note.channel == "sms"
    assert note.complaint_id == complaint_id
    assert note.language == language
    assert note.discreet == 1
    assert note.status == "sent"
    assert note.sent_at is not None
    assert note.provider_ref == f"noop:{note.notification_id}"
    # Discreet: only the complaint number and the sign-in prompt.
    assert note.body == DISCREET_TEMPLATES[language].format(public_id=public_id)
    assert public_id in note.body
    assert SECRET_TEXT not in note.body
    assert "received" not in note.body.lower() and "promise" not in note.body.lower()

    row = await load_outbox(db, outbox_id)
    assert row.status == "sent"
    assert row.lease_until is None and row.lease_owner is None

    # Running the task again is a no-op: no second notification, no second send.
    assert await deliver_outbox_row(db, outbox_id, now=NOW) == "skipped"
    assert len(await notifications(db)) == 1


async def test_non_discreet_submit_message_uses_the_full_template(db: Sessions) -> None:
    complaint_id, public_id, _ = await add_complaint(db, status="submitted", discreet=0)
    outbox_id = await add_outbox(db, TOPIC_SUBMITTED, {"complaint_id": complaint_id})

    assert await deliver_outbox_row(db, outbox_id, now=NOW) == "sent"

    note = (await notifications(db))[0]
    assert note.discreet == 0
    assert note.body == f"Your complaint {public_id} has been received. Sign in to track it."
    assert SECRET_TEXT not in note.body


async def test_department_reassigned_notifies_only_active_officers_of_that_department(
    db: Sessions,
) -> None:
    new_department = await add_department(db)
    other_department = await add_department(db)
    active_one = await add_officer_in(db, new_department)
    active_two = await add_officer_in(db, new_department)
    inactive = await add_officer_in(db, new_department, active=0)
    elsewhere = await add_officer_in(db, other_department)
    admin = await add_staff(db, "admin")
    complaint_id, public_id, _ = await add_complaint(db, status="assigned")
    outbox_id = await add_outbox(
        db,
        TOPIC_DEPARTMENT_REASSIGNED,
        {"complaint_id": complaint_id, "department_id": new_department},
    )

    assert await deliver_outbox_row(db, outbox_id, now=NOW) == "sent"

    rows = await notifications(db)
    assert sorted(n.recipient_id for n in rows) == sorted([active_one, active_two])
    assert {inactive, elsewhere, admin}.isdisjoint({n.recipient_id for n in rows})
    for note in rows:
        assert note.recipient_type == "staff"
        assert note.template_key == TOPIC_DEPARTMENT_REASSIGNED
        assert note.status == "sent"
        assert public_id in note.body and "Sign in" in note.body
        assert SECRET_TEXT not in note.body

    # Rerun does not duplicate, and no system alert event is written for a normal notice.
    assert await deliver_outbox_row(db, outbox_id, now=NOW) == "skipped"
    assert len(await notifications(db)) == 2
    assert await system_events(db) == []


@pytest.mark.parametrize(
    ("topic", "template"),
    [
        ("admin_alert.no_officer", {"complaint_id": "@complaint", "department_id": "D05"}),
        ("admin_alert.no_triage_officer", {}),
        ("admin_alert.no_triage_reveal", {"complaint_id": "@complaint"}),
        ("admin_alert.promise_broken", {"complaint_id": "@complaint", "promise_id": "P1"}),
    ],
)
async def test_admin_alerts_reach_every_active_admin_and_the_system_audit_chain(
    db: Sessions, topic: str, template: dict[str, str]
) -> None:
    admin_one = await add_staff(db, "admin")
    admin_two = await add_staff(db, "admin")
    await add_staff(db, "admin", active=0)
    officer = await add_staff(db, "officer")
    complaint_id, public_id, _ = await add_complaint(db, status="submitted")
    payload = {k: (complaint_id if v == "@complaint" else v) for k, v in template.items()}
    outbox_id = await add_outbox(db, topic, payload)

    assert await deliver_outbox_row(db, outbox_id, now=NOW) == "sent"

    rows = await notifications(db)
    assert sorted(n.recipient_id for n in rows) == sorted([admin_one, admin_two])
    assert officer not in {n.recipient_id for n in rows}
    for note in rows:
        assert note.recipient_type == "staff"
        assert note.template_key == topic
        assert note.status == "sent"
        assert "Sign in" in note.body
        assert SECRET_TEXT not in note.body
        if complaint_id in payload.values():
            assert public_id in note.body

    events = await system_events(db)
    assert [e.action for e in events] == [topic]
    assert events[0].complaint_id is None
    assert events[0].actor_type == "system"
    assert events[0].detail_json is not None
    assert events[0].detail_json["outbox_id"] == outbox_id
    assert chain_is_intact(events)

    assert await deliver_outbox_row(db, outbox_id, now=NOW) == "skipped"
    assert len(await notifications(db)) == 2
    assert len(await system_events(db)) == 1


@pytest.mark.parametrize("topic", ["webhook.department", "some.unknown.topic"])
async def test_unhandled_topics_go_dead_keep_the_row_and_alert_once(
    db: Sessions, topic: str
) -> None:
    admin = await add_staff(db, "admin")
    complaint_id, _, _ = await add_complaint(db, status="assigned")
    outbox_id = await add_outbox(
        db,
        topic,
        {
            "complaint_id": complaint_id,
            "department_id": "D05",
            "status": "assigned",
            "webhook_id": "mock-hook-1",
        },
    )

    assert await deliver_outbox_row(db, outbox_id, now=NOW) == "dead"

    row = await load_outbox(db, outbox_id)
    assert row.status == "dead"  # kept, never sent
    assert row.lease_until is None

    rows = await notifications(db)
    assert [n.recipient_id for n in rows] == [admin]
    alert = rows[0]
    assert alert.template_key == TOPIC_OUTBOX_DEAD
    assert alert.recipient_type == "staff"
    assert outbox_id in alert.body and topic in alert.body
    assert SECRET_TEXT not in alert.body

    events = await system_events(db)
    assert [e.action for e in events] == [TOPIC_OUTBOX_DEAD]
    assert events[0].detail_json is not None
    assert events[0].detail_json["topic"] == topic
    assert events[0].detail_json["outbox_id"] == outbox_id

    # No loop: the dead row does not create another outbox row, and a rerun does nothing.
    assert [r.id for r in await outbox_rows(db)] == [outbox_id]
    assert await deliver_outbox_row(db, outbox_id, now=NOW) == "skipped"
    assert len(await notifications(db)) == 1
    assert len(await system_events(db)) == 1


async def test_dead_outbox_alert_can_be_raised_directly_without_new_outbox_rows(
    db: Sessions,
) -> None:
    admin = await add_staff(db, "admin")
    outbox_id = await add_outbox(db, "webhook.department", {"complaint_id": "c1"})
    async with db.begin() as session:
        row = await session.get(Outbox, outbox_id)
        assert row is not None
        row.status = "dead"
        row.attempts = MAX_ATTEMPTS
        await alert_dead_outbox(session, row)

    assert [n.recipient_id for n in await notifications(db)] == [admin]
    assert [r.id for r in await outbox_rows(db)] == [outbox_id]


# Watchtower --------------------------------------------------------------------------


async def test_watchtower_breaks_overdue_promise_escalates_notifies_and_reruns_as_noop(
    db: Sessions,
) -> None:
    filed = NOW - timedelta(days=2)  # assignment due 1 day ago; first_update due tomorrow
    complaint_id, public_id, citizen_id = await add_complaint(
        db, status="in_progress", filed_at=filed, promise_sla=7, discreet=0
    )
    async with db.begin() as session:
        report = await check_promises(session, now=NOW)

    assert (report.broken, report.escalated, report.alerts, report.notified) == (1, 1, 0, 1)
    complaint = await load_complaint(db, complaint_id)
    assert complaint.status == "escalated"

    async with db() as session:
        promises = list(
            await session.scalars(
                select(Promise).where(Promise.complaint_id == complaint_id).order_by(Promise.seq)
            )
        )
    assert [p.status for p in promises] == ["broken", "pending", "pending"]
    assert promises[0].resolved_at is not None

    events = await complaint_events(db, complaint_id)
    assert [e.action for e in events] == ["promises_created", "promise_broken", "status_changed"]
    assert events[-1].from_status == "in_progress" and events[-1].to_status == "escalated"
    assert events[-1].policy_rule == "promise_broken"
    assert chain_is_intact(events)

    rows = await outbox_rows(db)
    assert [(r.topic, r.status) for r in rows] == [(TOPIC_PROMISE_BROKEN, "queued")]
    row = rows[0]
    assert row.payload == {"complaint_id": complaint_id, "promise_id": promises[0].promise_id}
    # Deterministic id: the same promise can never queue a second notification.
    assert row.id == stable_ulid(TOPIC_PROMISE_BROKEN, promises[0].promise_id)

    # Second sweep at the same or a later moment: nothing repeats.
    before_events = len(events)
    async with db.begin() as session:
        again = await check_promises(session, now=NOW)
    async with db.begin() as session:
        later = await check_promises(session, now=NOW + timedelta(hours=1))
    assert (again.broken, again.escalated, again.notified) == (0, 0, 0)
    assert (later.broken, later.escalated, later.notified) == (0, 0, 0)
    assert len(await complaint_events(db, complaint_id)) == before_events
    assert len(await outbox_rows(db)) == 1

    # Deliver the queued citizen notification.
    assert await deliver_outbox_row(db, row.id, now=NOW) == "sent"
    notes = await notifications(db)
    assert len(notes) == 1
    assert notes[0].recipient_id == citizen_id
    assert notes[0].template_key == "promise_broken"
    assert notes[0].body == (
        f"We missed a promise on complaint {public_id}. Sign in to see what happens next."
    )
    assert SECRET_TEXT not in notes[0].body


@pytest.mark.parametrize("status", ["assigned", "in_progress", "reopened"])
async def test_watchtower_escalates_every_guarded_status(db: Sessions, status: str) -> None:
    filed = NOW - timedelta(days=2)
    complaint_id, _, _ = await add_complaint(db, status=status, filed_at=filed, promise_sla=7)
    async with db.begin() as session:
        report = await check_promises(session, now=NOW)

    assert (report.broken, report.escalated, report.alerts, report.notified) == (1, 1, 0, 1)
    assert (await load_complaint(db, complaint_id)).status == "escalated"
    topics = [r.topic for r in await outbox_rows(db)]
    assert topics == [TOPIC_PROMISE_BROKEN]  # status moved, so no admin alert row


@pytest.mark.parametrize(
    "status",
    [
        "submitted",
        "triaged",
        "flagged_for_review",
        "awaiting_info",
        "resolved_pending_confirmation",
        "escalated",
    ],
)
async def test_watchtower_without_a_guarded_move_records_escalation_and_alerts_an_admin(
    db: Sessions, status: str
) -> None:
    admin = await add_staff(db, "admin")
    filed = NOW - timedelta(days=2)
    complaint_id, public_id, _ = await add_complaint(
        db, status=status, filed_at=filed, promise_sla=7
    )

    async with db.begin() as session:
        report = await check_promises(session, now=NOW)

    assert (report.broken, report.escalated, report.alerts, report.notified) == (1, 0, 1, 1)
    # The guard table is not changed: status stays as it was.
    assert (await load_complaint(db, complaint_id)).status == status

    events = await complaint_events(db, complaint_id)
    assert [e.action for e in events] == ["promises_created", "promise_broken", "escalated"]
    escalation = events[-1]
    assert escalation.policy_rule == "promise_broken"
    assert escalation.actor_type == "system"
    assert escalation.complaint_id == complaint_id
    assert escalation.detail_json is not None
    assert escalation.detail_json["status"] == status
    assert escalation.detail_json["status_changed"] is False
    assert chain_is_intact(events)

    rows = await outbox_rows(db)
    assert sorted(r.topic for r in rows) == sorted(
        [TOPIC_PROMISE_BROKEN, TOPIC_ADMIN_PROMISE_BROKEN]
    )

    # Nothing repeats on a second run.
    async with db.begin() as session:
        again = await check_promises(session, now=NOW + timedelta(minutes=5))
    assert (again.broken, again.escalated, again.alerts, again.notified) == (0, 0, 0, 0)
    assert len(await outbox_rows(db)) == 2

    # Delivering the admin alert reaches admins with the public id and signs a system event.
    alert_row = next(r for r in rows if r.topic == TOPIC_ADMIN_PROMISE_BROKEN)
    assert await deliver_outbox_row(db, alert_row.id, now=NOW) == "sent"
    notes = await notifications(db)
    assert [n.recipient_id for n in notes] == [admin]
    assert notes[0].template_key == TOPIC_ADMIN_PROMISE_BROKEN
    assert public_id in notes[0].body and "Sign in" in notes[0].body
    sys_events = await system_events(db)
    assert [e.action for e in sys_events] == [TOPIC_ADMIN_PROMISE_BROKEN]
    assert chain_is_intact(sys_events)

    # The citizen notification is queued too.
    citizen_row = next(r for r in rows if r.topic == TOPIC_PROMISE_BROKEN)
    assert await deliver_outbox_row(db, citizen_row.id, now=NOW) == "sent"
    assert len([n for n in await notifications(db) if n.recipient_type == "citizen"]) == 1


@pytest.mark.parametrize("status", ["closed", "rejected"])
async def test_watchtower_breaks_overdue_promises_on_closed_cases_without_escalating(
    db: Sessions, status: str
) -> None:
    await add_staff(db, "admin")
    filed = NOW - timedelta(days=10)  # every promise is overdue
    complaint_id, _, _ = await add_complaint(db, status=status, filed_at=filed, promise_sla=7)

    async with db.begin() as session:
        report = await check_promises(session, now=NOW)

    # Closed or resolved later does not make a missed promise kept.
    assert (report.broken, report.escalated, report.alerts, report.notified) == (3, 0, 0, 0)
    async with db() as session:
        promises = list(
            await session.scalars(
                select(Promise).where(Promise.complaint_id == complaint_id).order_by(Promise.seq)
            )
        )
    assert [p.status for p in promises] == ["broken", "broken", "broken"]
    assert (await load_complaint(db, complaint_id)).status == status
    events = await complaint_events(db, complaint_id)
    assert [e.action for e in events] == ["promises_created"] + ["promise_broken"] * 3
    assert chain_is_intact(events)
    assert await outbox_rows(db) == []  # no citizen notification, no admin alert

    async with db.begin() as session:
        again = await check_promises(session, now=NOW)
    assert (again.broken, again.notified) == (0, 0)


async def test_watchtower_leaves_promises_that_are_not_due_yet(db: Sessions) -> None:
    complaint_id, _, _ = await add_complaint(db, status="assigned", filed_at=NOW, promise_sla=7)

    async with db.begin() as session:
        report = await check_promises(session, now=NOW + timedelta(seconds=1))

    assert (report.broken, report.escalated, report.notified) == (0, 0, 0)
    assert (await load_complaint(db, complaint_id)).status == "assigned"
    async with db() as session:
        statuses = list(
            await session.scalars(
                select(Promise.status).where(Promise.complaint_id == complaint_id)
            )
        )
    assert statuses == ["pending", "pending", "pending"]
    assert await outbox_rows(db) == []


async def test_watchtower_breaks_only_what_is_due_and_then_the_next_one_later(db: Sessions) -> None:
    filed = NOW - timedelta(days=2)
    complaint_id, _, _ = await add_complaint(db, status="assigned", filed_at=filed, promise_sla=7)
    async with db.begin() as session:
        first = await check_promises(session, now=NOW)
    assert (first.broken, first.escalated) == (1, 1)

    # Later, past first_update (filed + 3 days) but before resolution (filed + 7 days).
    async with db.begin() as session:
        second = await check_promises(session, now=filed + timedelta(days=4))
    assert (second.broken, second.escalated, second.alerts, second.notified) == (1, 0, 1, 1)
    async with db() as session:
        promises = list(
            await session.scalars(
                select(Promise).where(Promise.complaint_id == complaint_id).order_by(Promise.seq)
            )
        )
    assert [p.status for p in promises] == ["broken", "broken", "pending"]
    assert len(await outbox_rows(db)) == 3  # 2 citizen + 1 admin alert


# Retention ---------------------------------------------------------------------------


async def test_retention_purges_idempotency_after_24h_and_unsubmitted_drafts_7d_from_creation(
    db: Sessions,
) -> None:
    old_key, new_key = new_ulid(), new_ulid()

    async def intake(session_id: str, status: str, created: timedelta) -> None:
        created_at = NOW - created
        session.add(
            IntakeSession(
                session_id=session_id,
                language="en",
                status=status,
                created_at=created_at,
                expires_at=created_at + timedelta(hours=24),
            )
        )

    async with db.begin() as session:
        session.add_all(
            [
                IdempotencyKey(
                    subject_key="s",
                    endpoint="e",
                    idem_key=old_key,
                    request_hash="h",
                    created_at=NOW - timedelta(hours=25),
                ),
                IdempotencyKey(
                    subject_key="s",
                    endpoint="e",
                    idem_key=new_key,
                    request_hash="h",
                    created_at=NOW - timedelta(hours=23),
                ),
            ]
        )
        # 8 days old, still open: deleted (7 days after created_at, not after expires_at).
        await intake("draft-old", "open", timedelta(days=8))
        # 6 days old and expired yesterday, still within 7 days of creation: kept.
        await intake("draft-expired-recent", "open", timedelta(days=6))
        # Submitted 8 days ago: kept, it is no longer a draft.
        await intake("submitted-old", "submitted", timedelta(days=8))
        # 1 day old: kept.
        await intake("draft-new", "open", timedelta(days=1))
        # Abandoned marker with an old timestamp: not an open draft, kept.
        await intake("abandoned-old", "abandoned", timedelta(days=30))

    async with db.begin() as session:
        report = await purge_expired(session, now=NOW)

    assert (report.idempotency_deleted, report.drafts_deleted) == (1, 1)
    async with db() as session:
        keys = set(await session.scalars(select(IdempotencyKey.idem_key)))
        drafts = set(await session.scalars(select(IntakeSession.session_id)))
    assert keys == {new_key}
    assert drafts == {"draft-expired-recent", "submitted-old", "draft-new", "abandoned-old"}

    # Running again deletes nothing more.
    async with db.begin() as session:
        again = await purge_expired(session, now=NOW)
    assert (again.idempotency_deleted, again.drafts_deleted) == (0, 0)


# Topic handling contract -------------------------------------------------------------


async def test_citizen_notification_without_a_citizen_is_handled_without_a_row(
    db: Sessions,
) -> None:
    complaint_id, _, citizen_id = await add_complaint(db, status="submitted", citizen=False)
    assert citizen_id is None
    outbox_id = await add_outbox(db, TOPIC_SUBMITTED, {"complaint_id": complaint_id})

    assert await deliver_outbox_row(db, outbox_id, now=NOW) == "sent"
    assert await notifications(db) == []


async def test_unknown_citizen_complaint_payload_fails_then_can_be_fixed(db: Sessions) -> None:
    outbox_id = await add_outbox(db, TOPIC_SUBMITTED, {"complaint_id": "does-not-exist"})
    assert await deliver_outbox_row(db, outbox_id, now=NOW) == "failed"
    row = await load_outbox(db, outbox_id)
    assert row.status == "failed" and row.attempts == 0
    assert await notifications(db) == []


async def test_handle_outbox_topic_returns_sent_count(db: Sessions) -> None:
    complaint_id, _, _ = await add_complaint(db, status="submitted", discreet=0)
    outbox_id = await add_outbox(db, TOPIC_SUBMITTED, {"complaint_id": complaint_id})
    async with db.begin() as session:
        row = await session.get(Outbox, outbox_id)
        assert row is not None
        assert await handle_outbox_topic(session, row) == 1
        # Re-processing the same row in the same transaction sends nothing new.
        assert await handle_outbox_topic(session, row) == 0

    # A sender error surfaces as NotificationDeliveryError from the domain layer.
    second_outbox = await add_outbox(db, TOPIC_SUBMITTED, {"complaint_id": complaint_id})

    class Boom:
        async def send(self, notification: Notification) -> str:
            raise RuntimeError("down")

    async with db() as session:
        row = await session.get(Outbox, second_outbox)
        assert row is not None
        with pytest.raises(NotificationDeliveryError):
            await handle_outbox_topic(session, row, sender=Boom())
        await session.rollback()
    assert await count_rows(db, Notification) == 1  # only the sent row from the first pass
