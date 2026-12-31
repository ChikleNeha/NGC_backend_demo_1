"""One time codes for citizens, staff and step up (spec 5.2 to 5.4, 5.9)."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial

import structlog
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.errors import AppError, ErrorCode
from app.auth.crypto import (
    FieldCipher,
    constant_time_equals,
    email_hash,
    keyed_hash,
    new_otp_code,
    new_ulid,
)
from app.auth.delivery import DeliveryError, EmailSender, SmsSender
from app.auth.rate_limit import RateLimiter, Rule
from app.config import Environment, Settings
from app.db.models import Citizen, OtpChallenge, StaffUser

TEST_CODE = "000000"
CITIZEN_MINUTES = 5
STAFF_MINUTES = 10
MAX_ATTEMPTS = 3
HOUR = 3600
WRONG_CODE = "The code is wrong or has expired."

COOLDOWN = Rule("otp_cooldown", 1, 30)
PER_SUBJECT = Rule("otp_subject", 5, HOUR)
PER_IP = Rule("otp_ip", 20, HOUR)
PER_DEVICE = Rule("otp_device", 10, HOUR)
VERIFY_CHALLENGE = Rule("verify_challenge", 10, 600)
VERIFY_IP = Rule("verify_ip", 10, 600)

Send = Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class OtpRequested:
    challenge_id: str
    send: Send | None  # run after the response; None when there is nobody to send to
    headers: dict[str, str]


def phone_context(citizen_id: str) -> str:
    return f"citizens.phone:{citizen_id}"


def email_context(staff_id: str) -> str:
    return f"staff_users.email:{staff_id}"


class OtpService:
    def __init__(
        self,
        db: async_sessionmaker[AsyncSession],
        limiter: RateLimiter,
        cipher: FieldCipher,
        email: EmailSender,
        sms: SmsSender,
        settings: Settings,
    ) -> None:
        self._db = db
        self._limiter = limiter
        self._cipher = cipher
        self._email = email
        self._sms = sms
        self._settings = settings

    def phone_hash(self, phone: str) -> str:
        return keyed_hash(self._settings.phone_pepper, "phone", phone)

    def email_hash(self, email: str) -> str:
        return email_hash(self._settings.phone_pepper, email)

    def client_hash(self, kind: str, value: str) -> str:
        return keyed_hash(self._settings.session_secret, kind, value)

    # Requesting a code

    async def request_citizen(
        self, phone: str, purpose: str, ip: str, device_id: str | None
    ) -> OtpRequested:
        if not phone.startswith(tuple(self._settings.otp_allowed_prefixes)):
            raise AppError(ErrorCode.VALIDATION_ERROR, "This phone number is not supported.")
        subject = self.phone_hash(phone)
        headers = await self._limit_request(subject, ip, device_id)
        challenge_id, code = await self._create(
            "citizen", subject, purpose, CITIZEN_MINUTES, ip, device_id
        )
        send = partial(self._deliver, self._sms, phone, code, CITIZEN_MINUTES)
        return OtpRequested(challenge_id, send, headers)

    async def request_staff(self, email: str, ip: str, device_id: str | None) -> OtpRequested:
        email = email.strip().lower()
        subject = self.email_hash(email)
        headers = await self._limit_request(subject, ip, device_id)
        async with self._db() as db:
            staff_id = await db.scalar(
                select(StaffUser.staff_id).where(
                    StaffUser.email_hash == subject, StaffUser.active == 1
                )
            )
        if not staff_id:
            return OtpRequested(new_ulid(), None, headers)  # same answer as a real one
        challenge_id, code = await self._create(
            "staff", subject, "signin", STAFF_MINUTES, ip, device_id
        )
        send = partial(self._deliver, self._email, email, code, STAFF_MINUTES)
        return OtpRequested(challenge_id, send, headers)

    async def request_step_up(self, staff_id: str, ip: str, device_id: str | None) -> OtpRequested:
        async with self._db() as db:
            staff = await db.get(StaffUser, staff_id)
        if staff is None or not staff.active:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        email = self._cipher.decrypt(staff.email_key_id, staff.email_enc, email_context(staff_id))
        headers = await self._limit_request(staff.email_hash, ip, device_id)
        challenge_id, code = await self._create(
            "staff", staff.email_hash, "step_up", STAFF_MINUTES, ip, device_id
        )
        send = partial(self._deliver, self._email, email, code, STAFF_MINUTES)
        return OtpRequested(challenge_id, send, headers)

    # Verifying a code

    async def verify_citizen(self, challenge_id: str, phone: str, code: str, ip: str) -> str:
        """Return the citizen id, creating the record on the first success."""
        subject = self.phone_hash(phone)
        await self._consume(challenge_id, code, ip, "citizen", subject, ("file", "track", "signin"))
        citizen_id = new_ulid()
        encrypted = self._cipher.encrypt(phone, phone_context(citizen_id))
        async with self._db.begin() as db:
            await db.execute(
                insert(Citizen)
                .values(
                    citizen_id=citizen_id,
                    phone_hash=subject,
                    phone_enc=encrypted.blob,
                    phone_key_id=encrypted.key_id,
                    phone_last4=phone[-4:],
                )
                .on_conflict_do_nothing(index_elements=[Citizen.phone_hash])
            )
            found = await db.execute(
                select(Citizen.citizen_id).where(Citizen.phone_hash == subject)
            )
            return found.scalar_one()

    async def verify_staff(self, challenge_id: str, email: str, code: str, ip: str) -> str:
        subject = self.email_hash(email)
        await self._consume(challenge_id, code, ip, "staff", subject, ("signin",))
        async with self._db() as db:
            staff_id = await db.scalar(
                select(StaffUser.staff_id).where(
                    StaffUser.email_hash == subject, StaffUser.active == 1
                )
            )
        if staff_id is None:
            raise AppError(ErrorCode.UNAUTHENTICATED, WRONG_CODE)
        return staff_id

    async def verify_step_up(self, challenge_id: str, staff_id: str, code: str, ip: str) -> None:
        async with self._db() as db:
            staff = await db.get(StaffUser, staff_id)
        if staff is None or not staff.active:
            raise AppError(ErrorCode.UNAUTHENTICATED)
        await self._consume(challenge_id, code, ip, "staff", staff.email_hash, ("step_up",))

    # Internals

    async def _limit_request(self, subject: str, ip: str, device_id: str | None) -> dict[str, str]:
        daily = Rule("otp_daily", self._settings.otp_daily_budget, 24 * HOUR)
        checks = [
            (COOLDOWN, subject),
            (PER_SUBJECT, subject),
            (PER_IP, self.client_hash("ip", ip)),
            (daily, "all"),
        ]
        if device_id:
            checks.append((PER_DEVICE, self.client_hash("device", device_id)))
        decision = await self._limiter.hit(checks)
        if not decision.allowed and decision.rule == daily:
            structlog.get_logger(__name__).error("otp_daily_budget_exhausted")
        decision.raise_if_blocked()
        return decision.headers()

    async def _create(
        self,
        subject_type: str,
        subject: str,
        purpose: str,
        minutes: int,
        ip: str,
        device_id: str | None,
    ) -> tuple[str, str]:
        challenge_id = new_ulid()
        # The fixed test code is for citizens only. Staff always get a real random
        # code (emailed) so no account can ever sign in with 000000.
        test_mode = (
            subject_type == "citizen"
            and self._settings.otp_test_mode
            and self._settings.env is not Environment.PRODUCTION
        )
        code = TEST_CODE if test_mode else new_otp_code()
        async with self._db.begin() as db:
            db.add(
                OtpChallenge(
                    challenge_id=challenge_id,
                    subject_type=subject_type,
                    subject_key=subject,
                    purpose=purpose,
                    code_hash=self._code_hash(challenge_id, code),
                    expires_at=datetime.now(UTC) + timedelta(minutes=minutes),
                    ip_hash=self.client_hash("ip", ip),
                    device_hash=self.client_hash("device", device_id) if device_id else None,
                )
            )
        return challenge_id, code

    async def _consume(
        self,
        challenge_id: str,
        code: str,
        ip: str,
        subject_type: str,
        subject: str,
        purposes: tuple[str, ...],
    ) -> None:
        decision = await self._limiter.hit(
            [
                (VERIFY_CHALLENGE, self.client_hash("challenge", challenge_id)),
                (VERIFY_IP, self.client_hash("ip", ip)),
            ]
        )
        decision.raise_if_blocked()

        now = datetime.now(UTC)
        matches = False
        # The attempt is committed even when the code is wrong. The row lock makes it single use.
        async with self._db.begin() as db:
            result = await db.execute(
                update(OtpChallenge)
                .where(
                    OtpChallenge.challenge_id == challenge_id,
                    OtpChallenge.subject_type == subject_type,
                    OtpChallenge.subject_key == subject,
                    OtpChallenge.purpose.in_(purposes),
                    OtpChallenge.consumed_at.is_(None),
                    OtpChallenge.expires_at > now,
                    OtpChallenge.attempts < MAX_ATTEMPTS,
                )
                .values(attempts=OtpChallenge.attempts + 1)
                .returning(OtpChallenge.code_hash)
            )
            stored = result.scalar_one_or_none()
            if stored and constant_time_equals(stored, self._code_hash(challenge_id, code)):
                matches = True
                await db.execute(
                    update(OtpChallenge)
                    .where(OtpChallenge.challenge_id == challenge_id)
                    .values(consumed_at=now)
                )
        if not matches:
            raise AppError(ErrorCode.UNAUTHENTICATED, WRONG_CODE)

    def _code_hash(self, challenge_id: str, code: str) -> str:
        return keyed_hash(self._settings.otp_hmac_secret, "otp", f"{challenge_id}:{code}")

    async def _deliver(
        self, sender: EmailSender | SmsSender, to: str, code: str, minutes: int
    ) -> None:
        try:
            await sender.send_code(to, code, minutes)
        except DeliveryError:
            structlog.get_logger(__name__).error("otp_delivery_failed")
