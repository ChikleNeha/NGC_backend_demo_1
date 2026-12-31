"""Phase 7 Slice C: closure verifier, review items and confirmation reminders."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from pydantic import SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.llm as llm
from app.auth.crypto import FieldCipher, new_ulid
from app.config import Settings
from app.db.models import (
    Category,
    Citizen,
    ClosureVerification,
    Complaint,
    ComplaintEvent,
    ConfirmationReminder,
    Department,
    EvidenceItem,
    Notification,
    Outbox,
    ReviewItem,
)
from app.db.session import create_db_engine, create_session_factory
from app.domain.audit import append_event, chain_is_intact
from app.domain.closure import (
    ClosureVerifierOutput,
    load_resolution_note,
    send_confirmation_reminders,
    store_resolution_note,
    verify_closure,
)
from app.domain.notifications import (
    TOPIC_CONFIRMATION_REMINDER,
    NoopSender,
    handle_outbox_topic,
    render_citizen,
)
from app.llm.types import LLMResponse

pytestmark = pytest.mark.asyncio

Sessions = async_sessionmaker[AsyncSession]
NOW = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
CLEAN = text(
    "TRUNCATE complaints, complaint_events, promises, notifications, outbox,"
    " risk_scores, complaint_clusters, cluster_members, categories, departments,"
    " staff_users, staff_departments, review_items, citizens, evidence_items,"
    " closure_verifications, confirmation_reminders, fix_watch_links CASCADE"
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


async def _dept_and_category(db: Sessions, *, sensitive: int = 0) -> tuple[str, str]:
    department_id = new_ulid()
    category_id = new_ulid()
    async with db.begin() as session:
        session.add(Department(department_id=department_id, name="Water"))
        await session.flush()
        session.add(
            Category(
                category_id=category_id,
                category="Water Supply",
                subcategory="Leakage",
                responsible_department_id=department_id,
                sla_days=10,
                sensitive=sensitive,
                auto_resolution_allowed=0,
            )
        )
    return department_id, category_id


async def _citizen(db: Sessions) -> str:
    citizen_id = new_ulid()
    async with db.begin() as session:
        session.add(
            Citizen(
                citizen_id=citizen_id,
                phone_hash=citizen_id,
                phone_enc=b"x",
                phone_key_id="v1",
                phone_last4="0000",
                preferred_language="en",
            )
        )
    return citizen_id


async def _complaint(
    db: Sessions,
    *,
    status: str = "resolved_pending_confirmation",
    category_id: str | None = None,
    department_id: str | None = None,
    citizen_id: str | None = None,
    text_masked: str = "Leak for three days near 9876543210",
    sensitive: int = 0,
    identity_hidden: int = 0,
    resolved_at: datetime | None = NOW,
    closed_at: datetime | None = None,
    filed_at: datetime = NOW - timedelta(days=1),
    discreet_messages: int = 1,
    data_origin: str = "live",
) -> tuple[str, str]:
    complaint_id = new_ulid()
    public_id = f"GRV-{complaint_id[-7:]}"
    async with db.begin() as session:
        session.add(
            Complaint(
                complaint_id=complaint_id,
                public_id=public_id,
                citizen_id=citizen_id,
                language="en",
                input_mode="text",
                text_original_enc=b"sealed",
                text_key_id="v1",
                text_masked=text_masked,
                category_id=category_id,
                department_id=department_id,
                locality="Market",
                taluka="Pune",
                status=status,
                filed_at=filed_at,
                status_changed_at=filed_at,
                resolved_at=resolved_at,
                closed_at=closed_at,
                sensitive=sensitive,
                identity_hidden=identity_hidden,
                discreet_messages=discreet_messages,
                data_origin=data_origin,
            )
        )
    return complaint_id, public_id


async def _add_evidence(db: Sessions, complaint_id: str, *, decision: str | None = None) -> str:
    evidence_id = new_ulid()
    async with db.begin() as session:
        session.add(
            EvidenceItem(
                evidence_id=evidence_id,
                complaint_id=complaint_id,
                role="after",
                sha256="a" * 64,
                phash="0" * 16,
                width=10,
                height=10,
                verdict="PLAUSIBLE",
                decision=decision,
            )
        )
    return evidence_id


def _model_response(*, answered: bool, confidence: float = 0.9, unanswered: int = 0) -> LLMResponse:
    return LLMResponse(
        text="{}",
        parsed=ClosureVerifierOutput(
            all_points_answered=answered,
            unanswered_count=unanswered,
            confidence=confidence,
        ),
        model="fake",
        route="verifier",
        prompt_version="closure/verifier/v1",
        tokens_in=1,
        tokens_out=1,
        tokens_cached=0,
        latency_ms=1,
    )


def _settings(auth_settings: Settings, **updates: object) -> Settings:
    return auth_settings.model_copy(update=updates)


async def test_note_and_evidence_are_required_for_configured_categories(
    db: Sessions, auth_settings: Settings
) -> None:
    dept, category = await _dept_and_category(db)
    complaint_id, public_id = await _complaint(db, category_id=category, department_id=dept)
    configured = _settings(auth_settings, closure_evidence_required_categories=[category])

    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        verification = await verify_closure(
            session,
            complaint,
            run_model=False,
            settings=configured,
            now=NOW,
        )
        assert verification.status == "failed"
        codes = [reason["code"] for reason in verification.reasons_json]
        assert "resolution_note_missing" in codes
        assert "evidence_required_missing" in codes
        assert complaint.status == "resolved_pending_confirmation"
        review = await session.scalar(
            select(ReviewItem).where(ReviewItem.complaint_id == complaint_id)
        )
        assert review is not None
        assert review.rule == "closure_verification_failed"
        assert review.status == "open"
        assert review.suggestion_json["reasons"] == verification.reasons_json

    # A note and non-rejected evidence make the deterministic checks pass.
    await _add_evidence(db, complaint_id)
    cipher = FieldCipher.from_settings(auth_settings)
    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        masked = store_resolution_note(complaint, "Fixed the leak near 9876543210", cipher)
        assert masked is not None and "9876543210" not in masked
        assert complaint.resolution_note_enc is not None
        assert complaint.resolution_note_enc != masked.encode()
        assert load_resolution_note(complaint, cipher) == masked
        passed = await verify_closure(
            session,
            complaint,
            resolution_note=masked,
            cipher=cipher,
            run_model=False,
            attempt_key="second",
            settings=configured,
            now=NOW,
        )
        assert passed.status == "passed"
        assert passed.reasons_json == []
        assert complaint.status == "resolved_pending_confirmation"
        assert complaint.public_id == public_id

    # Rejected evidence does not satisfy an evidence-required category.
    second_id, _ = await _complaint(db, category_id=category, department_id=dept)
    await _add_evidence(db, second_id, decision="rejected")
    async with db.begin() as session:
        complaint = await session.get(Complaint, second_id)
        assert complaint is not None
        store_resolution_note(complaint, "Marked as done", cipher)
        verification = await verify_closure(
            session,
            complaint,
            cipher=cipher,
            run_model=False,
            settings=configured,
            now=NOW,
        )
        codes = [reason["code"] for reason in verification.reasons_json]
        assert "evidence_required_missing" in codes
        assert complaint.status == "resolved_pending_confirmation"


async def test_failed_verification_is_idempotent_and_never_changes_status(
    db: Sessions, auth_settings: Settings
) -> None:
    dept, category = await _dept_and_category(db)
    complaint_id, _ = await _complaint(
        db, category_id=category, department_id=dept, status="resolved_pending_confirmation"
    )
    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        first = await verify_closure(session, complaint, run_model=False, now=NOW)
        second = await verify_closure(session, complaint, run_model=False, now=NOW)
        assert first.verification_id == second.verification_id
        assert first.status == "failed"
        assert complaint.status == "resolved_pending_confirmation"
        reviews = await session.scalar(
            select(func.count())
            .select_from(ReviewItem)
            .where(ReviewItem.complaint_id == complaint_id)
        )
        assert reviews == 1
        verifications = await session.scalar(
            select(func.count())
            .select_from(ClosureVerification)
            .where(ClosureVerification.complaint_id == complaint_id)
        )
        assert verifications == 1
        events = list(
            await session.scalars(
                select(ComplaintEvent)
                .where(ComplaintEvent.complaint_id == complaint_id)
                .order_by(ComplaintEvent.event_id)
            )
        )
        assert [event.action for event in events] == ["closure_verification_failed"]
        assert chain_is_intact(events)


async def test_raw_note_and_complaint_text_never_appear_in_audit_or_review(
    db: Sessions, auth_settings: Settings
) -> None:
    dept, category = await _dept_and_category(db)
    marker = "SECRET-NOTE-MARKER-42"
    text_marker = "SECRET-TEXT-MARKER-77"
    complaint_id, _ = await _complaint(
        db,
        category_id=category,
        department_id=dept,
        text_masked=f"Leak near {text_marker} call 9876543210",
    )
    cipher = FieldCipher.from_settings(auth_settings)
    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        masked = store_resolution_note(complaint, f"Done {marker}", cipher)
        verification = await verify_closure(
            session,
            complaint,
            resolution_note=masked,
            cipher=cipher,
            run_model=False,
            now=NOW,
        )
        assert verification.status == "passed"
        events = list(
            await session.scalars(
                select(ComplaintEvent).where(ComplaintEvent.complaint_id == complaint_id)
            )
        )
        review = await session.scalar(
            select(ReviewItem).where(ReviewItem.complaint_id == complaint_id)
        )
        blob = str([event.detail_json for event in events]) + str(
            review.suggestion_json if review else None
        )
        assert marker not in blob
        assert text_marker not in blob
        assert "9876543210" not in blob


async def test_model_replies_that_flag_points_fail_safely_to_review(
    db: Sessions, auth_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    dept, category = await _dept_and_category(db)
    complaint_id, _ = await _complaint(db, category_id=category, department_id=dept)

    async def unanswered(**_kwargs: object) -> LLMResponse:
        return _model_response(answered=False, unanswered=2, confidence=0.95)

    monkeypatch.setattr(llm, "complete", unanswered)
    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        verification = await verify_closure(
            session,
            complaint,
            resolution_note="Leak fixed",
            run_model=True,
            settings=auth_settings,
            now=NOW,
        )
        assert verification.status == "failed"
        assert verification.model_checked is True
        assert verification.model_outcome == "unanswered"
        assert verification.reasons_json[0]["code"] == "complaint_points_unanswered"
        assert complaint.status == "resolved_pending_confirmation"
        review = await session.scalar(
            select(ReviewItem).where(ReviewItem.complaint_id == complaint_id)
        )
        assert review is not None and review.status == "open"

    # Uncertainty is also a failed check, never a silent pass or close.
    second_id, _ = await _complaint(db, category_id=category, department_id=dept)

    async def uncertain(**_kwargs: object) -> LLMResponse:
        return _model_response(answered=True, confidence=0.2)

    monkeypatch.setattr(llm, "complete", uncertain)
    async with db.begin() as session:
        complaint = await session.get(Complaint, second_id)
        assert complaint is not None
        verification = await verify_closure(
            session,
            complaint,
            resolution_note="Leak fixed",
            settings=auth_settings,
            now=NOW,
        )
        assert verification.status == "failed"
        assert verification.model_outcome == "uncertain"
        assert verification.reasons_json[0]["code"] == "verifier_model_uncertain"
        assert complaint.status == "resolved_pending_confirmation"


async def test_model_failure_and_invalid_output_fail_safely_to_review(
    db: Sessions, auth_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    dept, category = await _dept_and_category(db)
    complaint_id, _ = await _complaint(db, category_id=category, department_id=dept)

    async def boom(**_kwargs: object) -> LLMResponse:
        raise RuntimeError("provider down")

    monkeypatch.setattr(llm, "complete", boom)
    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        verification = await verify_closure(
            session,
            complaint,
            resolution_note="Leak fixed",
            settings=auth_settings,
            now=NOW,
        )
        assert verification.status == "failed"
        assert verification.model_outcome == "error"
        assert verification.reasons_json == [{"code": "verifier_model_failed"}]
        assert complaint.status == "resolved_pending_confirmation"
        review = await session.scalar(
            select(ReviewItem).where(ReviewItem.complaint_id == complaint_id)
        )
        assert review is not None

    second_id, _ = await _complaint(db, category_id=category, department_id=dept)

    async def invalid(**_kwargs: object) -> LLMResponse:
        return LLMResponse(
            text="not-json",
            parsed=None,
            model="fake",
            route="verifier",
            prompt_version="closure/verifier/v1",
            tokens_in=1,
            tokens_out=1,
            tokens_cached=0,
            latency_ms=1,
        )

    monkeypatch.setattr(llm, "complete", invalid)
    async with db.begin() as session:
        complaint = await session.get(Complaint, second_id)
        assert complaint is not None
        verification = await verify_closure(
            session,
            complaint,
            resolution_note="Leak fixed",
            settings=auth_settings,
            now=NOW,
        )
        assert verification.status == "failed"
        assert verification.model_outcome == "invalid_output"


async def test_answered_verifier_passes_and_sealed_text_is_not_sent(
    db: Sessions, auth_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    dept, category = await _dept_and_category(db, sensitive=1)
    complaint_id, _ = await _complaint(
        db,
        category_id=category,
        department_id=dept,
        sensitive=1,
        text_masked="Leak near SECRET-TEXT-99 call 9876543210",
    )
    calls: list[dict[str, object]] = []

    async def answered(**kwargs: object) -> LLMResponse:
        calls.append(kwargs)
        return _model_response(answered=True, confidence=0.95)

    monkeypatch.setattr(llm, "complete", answered)
    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        verification = await verify_closure(
            session,
            complaint,
            resolution_note="Fixed near 9876543210",
            settings=auth_settings,
            now=NOW,
        )
        assert verification.status == "passed"
        assert verification.model_checked is False
        assert verification.model_outcome == "skipped_sealed"
        assert calls == []  # sealed complaints never reach the model

    # Non-sealed calls are masked before leaving the process.
    plain_id, _ = await _complaint(
        db,
        category_id=category,
        department_id=dept,
        text_masked="Leak near SECRET-TEXT-99 call 9876543210",
    )
    async with db.begin() as session:
        complaint = await session.get(Complaint, plain_id)
        assert complaint is not None
        verification = await verify_closure(
            session,
            complaint,
            resolution_note="Fixed call 9876543210",
            settings=auth_settings,
            now=NOW,
        )
        assert verification.status == "passed"
        assert verification.model_checked is True
        assert len(calls) == 1
        messages = calls[0]["messages"]
        prompt = str(messages)
        assert "9876543210" not in prompt
        assert "[PHONE]" in prompt


async def test_imported_synthetic_history_without_note_is_not_flagged(
    db: Sessions, auth_settings: Settings
) -> None:
    dept, category = await _dept_and_category(db)
    complaint_id, _ = await _complaint(
        db,
        category_id=category,
        department_id=dept,
        data_origin="synthetic_demo",
    )
    async with db.begin() as session:
        complaint = await session.get(Complaint, complaint_id)
        assert complaint is not None
        verification = await verify_closure(
            session,
            complaint,
            settings=auth_settings,
            now=NOW,
        )
        assert verification.status == "passed"
        assert verification.model_outcome == "skipped_no_note"


async def test_confirmation_reminders_are_idempotent_and_never_auto_close(
    db: Sessions, auth_settings: Settings
) -> None:
    citizen_id = await _citizen(db)
    dept, category = await _dept_and_category(db)
    due3, due3_public = await _complaint(
        db,
        category_id=category,
        department_id=dept,
        citizen_id=citizen_id,
        resolved_at=NOW - timedelta(days=3, hours=1),
        text_masked="PRIVATE-TEXT-MARKER",
    )
    not_due, _ = await _complaint(
        db,
        category_id=category,
        department_id=dept,
        citizen_id=citizen_id,
        resolved_at=NOW - timedelta(days=2),
    )
    closed_id, _ = await _complaint(
        db,
        status="closed",
        category_id=category,
        department_id=dept,
        citizen_id=citizen_id,
        resolved_at=NOW - timedelta(days=10),
        closed_at=NOW - timedelta(days=4),
    )
    replied, _ = await _complaint(
        db,
        category_id=category,
        department_id=dept,
        citizen_id=citizen_id,
        resolved_at=NOW - timedelta(days=5),
    )
    async with db.begin() as session:
        await append_event(
            session,
            complaint_id=replied,
            actor_type="citizen",
            action="citizen_message",
            detail={"note_length": 4},
        )

    async with db.begin() as session:
        report = await send_confirmation_reminders(session, now=NOW, settings=auth_settings)
        assert report.scheduled == 1
        assert report.already_present == 0
        rows = list(await session.scalars(select(ConfirmationReminder)))
        assert [(row.complaint_id, row.stage) for row in rows] == [(due3, 3)]
        outbox = list(await session.scalars(select(Outbox)))
        assert len(outbox) == 1
        assert outbox[0].topic == TOPIC_CONFIRMATION_REMINDER
        assert outbox[0].payload == {"complaint_id": due3, "stage": 3}
        assert "PRIVATE-TEXT-MARKER" not in str(outbox[0].payload)
        complaint = await session.get(Complaint, due3)
        assert complaint is not None and complaint.status == "resolved_pending_confirmation"
        other = await session.get(Complaint, not_due)
        assert other is not None and other.status == "resolved_pending_confirmation"
        closed = await session.get(Complaint, closed_id)
        assert closed is not None and closed.status == "closed"
        events = list(
            await session.scalars(
                select(ComplaintEvent)
                .where(ComplaintEvent.complaint_id == due3)
                .order_by(ComplaintEvent.event_id)
            )
        )
        assert [event.action for event in events] == ["confirmation_reminder_scheduled"]
        assert chain_is_intact(events)

    # Running again at the same time changes nothing.
    async with db.begin() as session:
        again = await send_confirmation_reminders(session, now=NOW, settings=auth_settings)
        assert again.scheduled == 0
        assert again.already_present == 1
        outbox_count = await session.scalar(select(func.count()).select_from(Outbox))
        assert outbox_count == 1
        event_count = await session.scalar(
            select(func.count())
            .select_from(ComplaintEvent)
            .where(
                ComplaintEvent.complaint_id == due3,
                ComplaintEvent.action == "confirmation_reminder_scheduled",
            )
        )
        assert event_count == 1

    # At day 7 only the new stage is queued; the complaint is still pending.
    async with db.begin() as session:
        report7 = await send_confirmation_reminders(
            session, now=NOW + timedelta(days=4), settings=auth_settings
        )
        assert report7.scheduled == 2  # stage 7 for due3 and the 5-day-old reply-pending
        stages = {
            (row.complaint_id, row.stage)
            for row in await session.scalars(select(ConfirmationReminder))
        }
        assert (due3, 7) in stages
        complaint = await session.get(Complaint, due3)
        assert complaint is not None
        assert complaint.status == "resolved_pending_confirmation"
        assert complaint.closed_at is None
        assert not any(
            row.complaint_id == replied and row.stage == 7
            for row in await session.scalars(select(ConfirmationReminder))
        )

    # Template is localized and discreet; delivery carries no raw complaint text.
    async with db.begin() as session:
        outbox_rows = list(await session.scalars(select(Outbox)))
        row = next(
            item
            for item in outbox_rows
            if item.payload.get("complaint_id") == due3 and item.payload.get("stage") == 3
        )
        delivered = await handle_outbox_topic(session, row, sender=NoopSender())
        assert delivered == 1
        notification = await session.scalar(
            select(Notification).where(
                Notification.recipient_type == "citizen",
                Notification.complaint_id == due3,
            )
        )
        assert notification is not None
        assert notification.template_key == "confirmation_reminder"
        assert due3_public in notification.body
        assert "PRIVATE-TEXT-MARKER" not in notification.body
        assert notification.body == render_citizen(
            "confirmation_reminder", "en", due3_public, discreet=True
        )
        # A duplicate delivery of the same outbox row adds no second notification.
        delivered_again = await handle_outbox_topic(session, row, sender=NoopSender())
        assert delivered_again == 0
        count = await session.scalar(
            select(func.count()).select_from(Notification).where(Notification.complaint_id == due3)
        )
        assert count == 1
