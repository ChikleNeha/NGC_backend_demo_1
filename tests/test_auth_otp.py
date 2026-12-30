from datetime import UTC, datetime, timedelta

import pytest
from redis.asyncio import Redis
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import FieldCipher, new_ulid
from app.auth.otp import TEST_CODE, OtpRequested, OtpService, email_context
from app.auth.rate_limit import RateLimiter
from app.config import Settings
from app.db.models import Citizen, OtpChallenge, StaffUser

PHONE = "+919876543210"
EMAIL = "officer@gmail.com"
IP = "10.0.0.1"
Db = async_sessionmaker[AsyncSession]


class Outbox:
    def __init__(self) -> None:
        self.codes: list[str] = []

    async def send_code(self, to: str, code: str, minutes: int) -> None:
        self.codes.append(code)


@pytest.fixture
def outbox() -> Outbox:
    return Outbox()


@pytest.fixture
def service(db: Db, auth_redis: Redis, auth_settings: Settings, outbox: Outbox) -> OtpService:
    return OtpService(
        db,
        RateLimiter(auth_redis),
        FieldCipher.from_settings(auth_settings),
        outbox,
        outbox,
        auth_settings,
    )


async def deliver(requested: OtpRequested, outbox: Outbox) -> str:
    assert requested.send is not None
    await requested.send()
    return outbox.codes[-1]


def wrong(code: str) -> str:
    return "111111" if code != "111111" else "222222"


async def assert_rejected(service: OtpService, challenge_id: str, phone: str, code: str) -> None:
    with pytest.raises(AppError) as error:
        await service.verify_citizen(challenge_id, phone, code, IP)
    assert error.value.code is ErrorCode.UNAUTHENTICATED


async def test_citizen_is_created_once_and_phone_is_encrypted(
    service: OtpService, outbox: Outbox, db: Db, auth_redis: Redis
) -> None:
    ids = []
    for _ in range(2):
        await auth_redis.flushdb()  # skip the resend cooldown
        requested = await service.request_citizen(PHONE, "signin", IP, None)
        code = await deliver(requested, outbox)
        ids.append(await service.verify_citizen(requested.challenge_id, PHONE, code, IP))

    assert ids[0] == ids[1]
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(Citizen)) == 1
        citizen = (await session.scalars(select(Citizen))).one()
    assert citizen.phone_last4 == "3210"
    assert PHONE.encode() not in citizen.phone_enc


async def test_code_is_single_use(service: OtpService, outbox: Outbox) -> None:
    requested = await service.request_citizen(PHONE, "signin", IP, None)
    code = await deliver(requested, outbox)
    await service.verify_citizen(requested.challenge_id, PHONE, code, IP)
    await assert_rejected(service, requested.challenge_id, PHONE, code)


async def test_three_wrong_attempts_lock_the_challenge(service: OtpService, outbox: Outbox) -> None:
    requested = await service.request_citizen(PHONE, "signin", IP, None)
    code = await deliver(requested, outbox)
    for _ in range(3):
        await assert_rejected(service, requested.challenge_id, PHONE, wrong(code))
    await assert_rejected(service, requested.challenge_id, PHONE, code)


async def test_expired_code_and_other_phone_are_rejected(
    service: OtpService, outbox: Outbox, db: Db
) -> None:
    requested = await service.request_citizen(PHONE, "signin", IP, None)
    code = await deliver(requested, outbox)
    await assert_rejected(service, requested.challenge_id, "+919000000000", code)

    async with db.begin() as session:
        await session.execute(
            update(OtpChallenge).values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
        )
    await assert_rejected(service, requested.challenge_id, PHONE, code)


async def test_request_limits_and_prefixes(service: OtpService) -> None:
    with pytest.raises(AppError) as blocked:
        await service.request_citizen("+15550001111", "signin", IP, None)
    assert blocked.value.code is ErrorCode.VALIDATION_ERROR

    await service.request_citizen(PHONE, "signin", IP, None)
    with pytest.raises(AppError) as limited:
        await service.request_citizen(PHONE, "signin", IP, None)
    assert limited.value.code is ErrorCode.RATE_LIMITED


async def test_unknown_staff_gets_no_code(service: OtpService, db: Db) -> None:
    requested = await service.request_staff("nobody@gmail.com", IP, None)
    assert requested.send is None
    assert len(requested.challenge_id) == 26
    async with db() as session:
        assert await session.scalar(select(func.count()).select_from(OtpChallenge)) == 0


async def test_staff_sign_in_and_step_up(
    service: OtpService, outbox: Outbox, db: Db, auth_settings: Settings, auth_redis: Redis
) -> None:
    staff_id = new_ulid()
    encrypted = FieldCipher.from_settings(auth_settings).encrypt(EMAIL, email_context(staff_id))
    async with db.begin() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=service.email_hash(EMAIL),
                email_enc=encrypted.blob,
                email_key_id=encrypted.key_id,
                role="officer",
            )
        )

    signin = await service.request_staff(EMAIL.upper(), IP, None)
    code = await deliver(signin, outbox)
    assert await service.verify_staff(signin.challenge_id, EMAIL, code, IP) == staff_id

    await auth_redis.flushdb()
    step_up = await service.request_step_up(staff_id, IP, None)
    code = await deliver(step_up, outbox)
    with pytest.raises(AppError):  # a step up code cannot sign in
        await service.verify_staff(step_up.challenge_id, EMAIL, code, IP)
    await service.verify_step_up(step_up.challenge_id, staff_id, code, IP)


async def test_test_mode_uses_the_fixed_code(
    db: Db, auth_redis: Redis, auth_settings: Settings, outbox: Outbox
) -> None:
    settings = auth_settings.model_copy(update={"otp_test_mode": True})
    service = OtpService(
        db,
        RateLimiter(auth_redis),
        FieldCipher.from_settings(settings),
        outbox,
        outbox,
        settings,
    )
    requested = await service.request_citizen(PHONE, "signin", IP, None)
    assert await deliver(requested, outbox) == TEST_CODE


async def test_test_mode_never_uses_the_fixed_code_for_staff(
    db: Db, auth_redis: Redis, auth_settings: Settings, outbox: Outbox
) -> None:
    settings = auth_settings.model_copy(update={"otp_test_mode": True})
    service = OtpService(
        db,
        RateLimiter(auth_redis),
        FieldCipher.from_settings(settings),
        outbox,
        outbox,
        settings,
    )
    staff_id = new_ulid()
    encrypted = FieldCipher.from_settings(settings).encrypt(EMAIL, email_context(staff_id))
    async with db.begin() as session:
        session.add(
            StaffUser(
                staff_id=staff_id,
                email_hash=service.email_hash(EMAIL),
                email_enc=encrypted.blob,
                email_key_id=encrypted.key_id,
                role="admin",
            )
        )

    requested = await service.request_staff(EMAIL, IP, None)
    assert requested.send is not None
    code = await deliver(requested, outbox)
    assert code != TEST_CODE
    assert len(code) == 6 and code.isdigit()
    assert await service.verify_staff(requested.challenge_id, EMAIL, code, IP) == staff_id
