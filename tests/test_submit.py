"""Submitting a complaint against a real Postgres (needs Docker). No LLM involved."""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher, new_ulid
from app.config import Settings
from app.db.models.complaint import Complaint, ReviewItem
from app.db.models.identity import Citizen, StaffDepartment, StaffUser
from app.db.models.outbox import Outbox
from app.db.models.reference import Category, Department
from app.domain.intake import DraftFields, start_session, update_draft
from app.domain.submit import SubmitIn, SubmitOut, submit_complaint

Sessions = async_sessionmaker[AsyncSession]
TEXT = "No water for three days, call 9800000000"
FIELDS = {"description": TEXT, "taluka": "Hingna", "locality": "Ward 4"}


@pytest.fixture
def cipher(auth_settings: Settings) -> FieldCipher:
    return FieldCipher.from_settings(auth_settings)


async def add_citizen(db: Sessions) -> str:
    citizen_id = new_ulid()
    async with db() as session:
        session.add(
            Citizen(
                citizen_id=citizen_id,
                phone_hash=citizen_id,
                phone_enc=b"x",
                phone_key_id="v1",
                phone_last4="0000",
            )
        )
        await session.commit()
    return citizen_id


async def add_category(db: Sessions, *, sensitive: int = 0, officer: bool = False) -> str:
    department_id, category_id, staff_id = new_ulid(), new_ulid(), new_ulid()
    async with db() as session:
        session.add(Department(department_id=department_id, name="Test"))
        await session.flush()
        session.add(
            Category(
                category_id=category_id,
                category="Test",
                responsible_department_id=department_id,
                sla_days=5,
                sensitive=sensitive,
            )
        )
        if officer:
            session.add(
                StaffUser(
                    staff_id=staff_id,
                    email_hash=staff_id,
                    email_enc=b"x",
                    email_key_id="v1",
                    role="officer",
                )
            )
            await session.flush()
            session.add(StaffDepartment(staff_id=staff_id, department_id=department_id))
        await session.commit()
    return category_id


async def draft(
    db: Sessions, cipher: FieldCipher, citizen_id: str | None, **fields: object
) -> tuple[str, str | None]:
    async with db() as session:
        intake, token = await start_session(
            session, language="en", filed_for_other=False, citizen_id=citizen_id
        )
        await update_draft(session, intake, DraftFields.model_validate(fields), cipher)
        await session.commit()
        return intake.session_id, token


async def submit(
    db: Sessions,
    cipher: FieldCipher,
    session_id: str,
    citizen_id: str,
    token: str | None = None,
    **body: object,
) -> SubmitOut:
    async with db() as session:
        result = await submit_complaint(
            session,
            session_id,
            SubmitIn.model_validate(body),
            citizen_id=citizen_id,
            token=token,
            cipher=cipher,
        )
        await session.commit()
        return result


async def load(db: Sessions, public_id: str) -> Complaint:
    async with db() as session:
        query = select(Complaint).where(Complaint.public_id == public_id)
        return (await session.scalars(query)).one()


async def test_files_encrypted_masked_and_assigned(db: Sessions, cipher: FieldCipher) -> None:
    citizen = await add_citizen(db)
    category = await add_category(db, officer=True)
    session_id, _ = await draft(db, cipher, citizen, category_id=category, **FIELDS)

    result = await submit(db, cipher, session_id, citizen)

    complaint = await load(db, result.public_id)
    assert result.status == "assigned"
    assert {p.kind for p in result.promises} == {"assignment", "first_update", "resolution"}
    assert b"water" not in complaint.text_original_enc
    assert "9800000000" not in complaint.text_masked
    async with db() as session:
        topics = await session.scalars(
            select(Outbox.topic).where(
                Outbox.payload["complaint_id"].astext == complaint.complaint_id
            )
        )
        assert "notification.complaint_submitted" in set(topics)


@pytest.mark.parametrize(("sensitive", "rule"), [(1, "sensitive_category"), (None, "no_category")])
async def test_goes_to_review(
    db: Sessions, cipher: FieldCipher, sensitive: int | None, rule: str
) -> None:
    citizen = await add_citizen(db)
    fields: dict[str, object] = dict(FIELDS)
    if sensitive:
        fields["category_id"] = await add_category(db, sensitive=sensitive)
    session_id, _ = await draft(db, cipher, citizen, **fields)

    result = await submit(db, cipher, session_id, citizen, discreet_messages=False)

    complaint = await load(db, result.public_id)
    assert result.status == "flagged_for_review"
    assert complaint.discreet_messages == int(bool(sensitive))
    async with db() as session:
        item = await session.scalar(
            select(ReviewItem).where(ReviewItem.complaint_id == complaint.complaint_id)
        )
        assert item is not None and item.rule == rule


async def test_missing_fields_are_rejected(db: Sessions, cipher: FieldCipher) -> None:
    citizen = await add_citizen(db)
    session_id, _ = await draft(db, cipher, citizen, description=TEXT)
    with pytest.raises(AppError) as error:
        await submit(db, cipher, session_id, citizen)
    assert error.value.code is ErrorCode.VALIDATION_ERROR


async def test_helper_needs_true_consent(db: Sessions, cipher: FieldCipher) -> None:
    citizen = await add_citizen(db)
    session_id, _ = await draft(db, cipher, citizen, **FIELDS)
    with pytest.raises(AppError) as error:
        await submit(db, cipher, session_id, citizen, filed_for_other=True)
    assert error.value.code is ErrorCode.VALIDATION_ERROR

    result = await submit(
        db, cipher, session_id, citizen, filed_for_other=True, consent_confirmed=True
    )
    complaint = await load(db, result.public_id)
    assert complaint.filed_by_helper == 1 and complaint.helper_consent_at is not None


async def test_anonymous_draft_binds_and_submits_once(db: Sessions, cipher: FieldCipher) -> None:
    citizen = await add_citizen(db)
    session_id, token = await draft(db, cipher, None, **FIELDS)
    await submit(db, cipher, session_id, citizen, token)

    with pytest.raises(AppError) as error:
        await submit(db, cipher, session_id, citizen)
    assert error.value.code is ErrorCode.CONFLICT
