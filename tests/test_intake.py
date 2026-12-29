"""Intake drafts against a real Postgres (needs Docker)."""

import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher, new_ulid, token_hash
from app.config import Settings
from app.db.models.complaint import IntakeSession
from app.db.models.identity import Citizen
from app.db.models.reference import Category, Department
from app.domain.intake import (
    DRAFT_TTL,
    DraftFields,
    draft_view,
    open_session,
    start_session,
    update_draft,
)
from app.domain.sensitivity import SEEN_KEY

Sessions = async_sessionmaker[AsyncSession]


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


async def add_category(db: Sessions, *, sensitive: int = 0) -> str:
    department_id, category_id = new_ulid(), new_ulid()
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
        await session.commit()
    return category_id


async def start(db: Sessions, citizen_id: str | None = None) -> tuple[str, str | None]:
    async with db() as session:
        intake, token = await start_session(
            session, language="en", filed_for_other=False, citizen_id=citizen_id
        )
        await session.commit()
        return intake.session_id, token


async def patch(
    db: Sessions,
    cipher: FieldCipher,
    session_id: str,
    *,
    citizen_id: str | None = None,
    token: str | None = None,
    **fields: object,
) -> None:
    async with db() as session:
        intake = await open_session(session, session_id, citizen_id=citizen_id, token=token)
        await update_draft(session, intake, DraftFields.model_validate(fields), cipher)
        await session.commit()


async def load(db: Sessions, session_id: str) -> IntakeSession:
    async with db() as session:
        intake = await session.get(IntakeSession, session_id)
        assert intake is not None
        return intake


async def refused(code: ErrorCode, call: object) -> None:
    with pytest.raises(AppError) as error:
        await call  # type: ignore[misc]
    assert error.value.code is code


async def test_anonymous_token_is_stored_hashed(db: Sessions) -> None:
    session_id, token = await start(db)
    assert token
    assert (await load(db, session_id)).anon_token_hash == token_hash(token)


async def test_new_session_expires_in_24_hours(db: Sessions) -> None:
    before = datetime.now(UTC)
    session_id, _ = await start(db)
    after = datetime.now(UTC)

    assert timedelta(hours=24) == DRAFT_TTL
    expires_at = (await load(db, session_id)).expires_at
    assert before + DRAFT_TTL <= expires_at <= after + DRAFT_TTL


async def test_description_is_encrypted_and_missing_fields_follow(
    db: Sessions, cipher: FieldCipher
) -> None:
    session_id, token = await start(db)
    await patch(db, cipher, session_id, token=token, description="No water for three days")

    intake = await load(db, session_id)
    assert b"water" not in (intake.description_enc or b"")
    assert "water" not in str(intake.draft_json)
    view = draft_view(intake, cipher)
    assert view.draft["description"] == "No water for three days"
    assert view.missing_required == ["taluka", "locality"]
    assert view.next_question_key == "ask_locality"

    await patch(db, cipher, session_id, token=token, taluka="Hingna", locality="Ward 4")
    assert draft_view(await load(db, session_id), cipher).next_question_key is None


async def test_typed_place_is_masked(db: Sessions, cipher: FieldCipher) -> None:
    session_id, token = await start(db)
    await patch(db, cipher, session_id, token=token, locality="Near 9800000000")
    assert (await load(db, session_id)).draft_json["locality"] == "Near [PHONE]"


async def test_sensitive_flag_survives_a_later_category(db: Sessions, cipher: FieldCipher) -> None:
    sensitive = await add_category(db, sensitive=1)
    ordinary = await add_category(db)
    session_id, token = await start(db)
    await patch(db, cipher, session_id, token=token, category_id=sensitive)
    await patch(db, cipher, session_id, token=token, category_id=ordinary)

    intake = await load(db, session_id)
    assert intake.draft_json[SEEN_KEY]["sensitive"] is True
    assert SEEN_KEY not in draft_view(intake, cipher).draft


async def test_bad_category_and_future_date_are_rejected(db: Sessions, cipher: FieldCipher) -> None:
    session_id, token = await start(db)
    await refused(
        ErrorCode.VALIDATION_ERROR,
        patch(db, cipher, session_id, token=token, category_id="nope"),
    )
    later = date.today() + timedelta(days=3)
    await refused(
        ErrorCode.VALIDATION_ERROR,
        patch(db, cipher, session_id, token=token, started_on=later),
    )


async def test_wrong_or_missing_token_is_not_found(db: Sessions, cipher: FieldCipher) -> None:
    session_id, _ = await start(db)
    for token in (None, "wrong"):
        await refused(ErrorCode.NOT_FOUND, patch(db, cipher, session_id, token=token))


async def test_bound_session_needs_that_citizen(db: Sessions, cipher: FieldCipher) -> None:
    owner, other = await add_citizen(db), await add_citizen(db)
    session_id, token = await start(db)
    await patch(db, cipher, session_id, citizen_id=owner, token=token)

    assert (await load(db, session_id)).anon_token_hash is None
    await refused(ErrorCode.NOT_FOUND, patch(db, cipher, session_id, token=token))
    await refused(ErrorCode.NOT_FOUND, patch(db, cipher, session_id, citizen_id=other, token=token))
    await patch(db, cipher, session_id, citizen_id=owner)


async def test_concurrent_binding_has_one_winner(db: Sessions, cipher: FieldCipher) -> None:
    first, second = await add_citizen(db), await add_citizen(db)
    session_id, token = await start(db)

    results = await asyncio.gather(
        patch(db, cipher, session_id, citizen_id=first, token=token),
        patch(db, cipher, session_id, citizen_id=second, token=token),
        return_exceptions=True,
    )

    failures = [r for r in results if r is not None]
    assert len(failures) == 1
    assert isinstance(failures[0], AppError) and failures[0].code is ErrorCode.NOT_FOUND


@pytest.mark.parametrize(
    ("values", "code"),
    [
        ({"expires_at": datetime(2020, 1, 1, tzinfo=UTC)}, ErrorCode.NOT_FOUND),
        ({"status": "submitted"}, ErrorCode.CONFLICT),
    ],
)
async def test_closed_sessions_are_refused(
    db: Sessions, cipher: FieldCipher, values: dict[str, object], code: ErrorCode
) -> None:
    owner = await add_citizen(db)
    session_id, _ = await start(db, citizen_id=owner)
    async with db() as session:
        intake = await session.get(IntakeSession, session_id)
        for name, value in values.items():
            setattr(intake, name, value)
        await session.commit()
    await refused(code, patch(db, cipher, session_id, citizen_id=owner))
