"""Account email delivery, with a private file outbox for local development only."""

import os
import smtplib
import ssl
import uuid
from email.message import EmailMessage
from urllib.parse import urlsplit

import httpx

from app.core.config import get_settings
from app.services.errors import Unavailable

UNAVAILABLE = "Password reset email is unavailable right now. Please contact your administrator."


def configured() -> bool:
    settings = get_settings()
    return bool(settings.resend_api_key if settings.email_provider == "resend" else settings.smtp_host)


def reset_base_url() -> str:
    settings = get_settings()
    base = (settings.app_base_url or "").rstrip("/")
    if not base and settings.environment != "production":
        base = "http://localhost:5173"
    try:
        parsed = urlsplit(base)
        valid = (
            parsed.scheme in ("http", "https")
            and bool(parsed.hostname)
            and not parsed.username
            and not parsed.password
            and not parsed.query
            and not parsed.fragment
            and not parsed.path
            and not any(character.isspace() for character in base)
        )
        if settings.environment == "production":
            valid = valid and parsed.scheme == "https" and configured()
    except ValueError:
        valid = False
    if not valid:
        raise Unavailable(UNAVAILABLE)
    return base


def send_account_email(recipient: str, subject: str, body: str) -> None:
    settings = get_settings()
    message = EmailMessage()
    message["From"] = settings.email_from or settings.smtp_from
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)

    if not configured():
        if settings.environment == "production":
            raise Unavailable(UNAVAILABLE)
        directory = settings.password_reset_outbox_dir
        directory.mkdir(parents=True, exist_ok=True)
        # Never served by the website or returned by a public API.
        destination = directory / f"{uuid.uuid4().hex}.eml"
        descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "wb") as output:
            output.write(message.as_bytes())
        return

    if settings.email_provider == "resend":
        with httpx.Client(timeout=10) as client:
            response = client.post(
                "https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {settings.resend_api_key}"},
                json={"from": str(message["From"]), "to": [recipient], "subject": subject, "text": body},
            )
            response.raise_for_status()
        return

    context = ssl.create_default_context()
    connection = (
        smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=10, context=context)
        if settings.smtp_security == "ssl"
        else smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10)
    )
    with connection as client:
        if settings.smtp_security == "starttls":
            client.starttls(context=context)
        if settings.smtp_username:
            client.login(settings.smtp_username, settings.smtp_password or "")
        client.send_message(message)
