import smtplib
from email.message import EmailMessage
from typing import Any, ClassVar

import pytest
from pydantic import SecretStr

from app.auth.delivery import DeliveryError, create_email_sender, create_sms_sender
from app.config import Environment, Settings


class FakeSMTP:
    calls: ClassVar[list[str]] = []
    sent: ClassVar[list[EmailMessage]] = []

    def __init__(self, host: str, port: int, **kwargs: Any) -> None:
        self.calls.append(f"connect {host}:{port}")

    def __enter__(self) -> "FakeSMTP":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def starttls(self, **kwargs: Any) -> None:
        self.calls.append("starttls")

    def send_message(self, message: EmailMessage) -> None:
        self.sent.append(message)


@pytest.fixture(autouse=True)
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeSMTP.calls.clear()
    FakeSMTP.sent.clear()
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)


def settings(env: Environment, **values: Any) -> Settings:
    defaults: dict[str, Any] = {
        "sms_adapter": "noop",
        "smtp_url": SecretStr("smtp://mail.test:1025"),
        "smtp_from_email": "verified@brevo.test",
    }
    return Settings.model_construct(env=env, **(defaults | values))


@pytest.mark.parametrize(
    ("env", "uses_tls"), [(Environment.LOCAL, False), (Environment.PRODUCTION, True)]
)
async def test_email_carries_the_code(env: Environment, uses_tls: bool) -> None:
    await create_email_sender(settings(env)).send_code("officer@civic.test", "123456", 10)

    message = FakeSMTP.sent[0]
    assert message["To"] == "officer@civic.test"
    assert message["From"] == "verified@brevo.test"
    assert "123456" in message.get_content()
    assert ("starttls" in FakeSMTP.calls) is uses_tls


async def test_failure_does_not_expose_the_recipient(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(self: FakeSMTP, message: EmailMessage) -> None:
        raise smtplib.SMTPRecipientsRefused({message["To"]: (550, b"no")})

    monkeypatch.setattr(FakeSMTP, "send_message", refuse)
    with pytest.raises(DeliveryError) as error:
        await create_email_sender(settings(Environment.LOCAL)).send_code(
            "officer@civic.test", "123456", 10
        )
    assert "officer" not in str(error.value)
    assert error.value.__suppress_context__


def test_noop_sms_is_rejected_in_production() -> None:
    create_sms_sender(settings(Environment.LOCAL))
    with pytest.raises(ValueError, match="production"):
        create_sms_sender(settings(Environment.PRODUCTION))


@pytest.mark.parametrize("url", [None, SecretStr("http://mail.test")])
def test_bad_smtp_setting_fails(url: SecretStr | None) -> None:
    with pytest.raises(ValueError, match="SMTP_URL"):
        create_email_sender(settings(Environment.LOCAL, smtp_url=url))


@pytest.mark.parametrize("from_email", [None, ""])
def test_missing_from_email_fails(from_email: str | None) -> None:
    with pytest.raises(ValueError, match="SMTP_FROM_EMAIL"):
        create_email_sender(settings(Environment.LOCAL, smtp_from_email=from_email))
