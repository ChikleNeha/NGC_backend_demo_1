"""Sends one time codes. Codes and recipients are never logged."""

import asyncio
import smtplib
import ssl
from email.message import EmailMessage
from typing import Protocol
from urllib.parse import unquote, urlsplit

from app.config import Environment, Settings

SMTP_TIMEOUT_SECONDS = 5.0


class DeliveryError(Exception):
    """The code could not be sent. The message never contains data."""


class EmailSender(Protocol):
    async def send_code(self, to: str, code: str, minutes: int) -> None: ...


class SmsSender(Protocol):
    async def send_code(self, to: str, code: str, minutes: int) -> None: ...


class NoopSmsSender:
    """Local use only: sign in with the fixed test code (OTP_TEST_MODE)."""

    async def send_code(self, to: str, code: str, minutes: int) -> None:
        return None


class SmtpEmailSender:
    def __init__(self, smtp_url: str, from_address: str, *, require_tls: bool) -> None:
        parts = urlsplit(smtp_url)
        if parts.scheme not in ("smtp", "smtps") or not parts.hostname:
            raise ValueError("SMTP_URL must look like smtp://host:port or smtps://host:port")
        self._implicit_tls = parts.scheme == "smtps"
        self._host = parts.hostname
        self._port = parts.port or (465 if self._implicit_tls else 587)
        self._username = unquote(parts.username) if parts.username else None
        self._password = unquote(parts.password or "")
        self._from = from_address
        self._require_tls = require_tls

    async def send_code(self, to: str, code: str, minutes: int) -> None:
        message = EmailMessage()
        message["From"] = self._from
        message["To"] = to
        message["Subject"] = "Your sign in code"
        message.set_content(
            f"Your code is {code}. It is valid for {minutes} minutes.\n"
            "If you did not ask for it, ignore this email."
        )
        try:
            await asyncio.to_thread(self._send, message)
        except (OSError, smtplib.SMTPException):
            # The original error can contain the address, so it is not chained.
            raise DeliveryError("email delivery failed") from None

    def _send(self, message: EmailMessage) -> None:
        context = ssl.create_default_context()
        client: smtplib.SMTP
        if self._implicit_tls:
            client = smtplib.SMTP_SSL(
                self._host, self._port, timeout=SMTP_TIMEOUT_SECONDS, context=context
            )
        else:
            client = smtplib.SMTP(self._host, self._port, timeout=SMTP_TIMEOUT_SECONDS)
        with client:
            if not self._implicit_tls and self._require_tls:
                client.starttls(context=context)
            if self._username:
                client.login(self._username, self._password)
            client.send_message(message)


def create_sms_sender(settings: Settings) -> SmsSender:
    if settings.sms_adapter != "noop":
        raise ValueError("SMS_ADAPTER must be 'noop'; no real provider is built yet")
    if settings.env is Environment.PRODUCTION:
        raise ValueError("SMS_ADAPTER=noop is not allowed in production")
    return NoopSmsSender()


def create_email_sender(settings: Settings) -> EmailSender:
    if settings.smtp_url is None:
        raise ValueError("SMTP_URL is required")
    return SmtpEmailSender(
        settings.smtp_url.get_secret_value(),
        f"no-reply@{settings.staff_email_domains[0]}",
        require_tls=settings.env is not Environment.LOCAL,
    )
