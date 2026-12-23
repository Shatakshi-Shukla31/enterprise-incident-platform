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


def resend_error_summary(response: httpx.Response) -> str:
    """Describe known provider errors without logging raw responses or email content.

    Provider messages can include recipients or echo invalid input. Only fixed
    descriptions leave this function, even when an unexpected response is returned.
    """
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    name = payload.get("name")
    message = payload.get("message")
    name = name.casefold() if isinstance(name, str) else ""
    message = message.casefold() if isinstance(message, str) else ""
    status = response.status_code

    if "only send testing emails" in message or name == "onboarding_recipient_not_a_member":
        reason = (
            "test_recipient_not_allowed: the onboarding sender can send only to the Resend account email. "
            "Use that exact recipient or verify a sending domain."
        )
    elif "domain" in message and "not verified" in message:
        reason = (
            "sender_domain_not_verified: set EMAIL_FROM to onboarding@resend.dev for self-testing, "
            "or use an address on your verified domain."
        )
    elif name in {"invalid_permission", "restricted_api_key"} and "only send emails" in message:
        reason = "api_key_permissions: check the API key permissions in Resend."
    elif name in {"restricted_api_key", "suspended_api_key"}:
        reason = "api_key_inactive: check that the Resend API key is active and permits sending."
    elif status == 401 or name == "missing_api_key" or "api key is invalid" in message:
        reason = "api_key_invalid: replace RESEND_API_KEY in Render with an active key from this Resend account."
    elif name == "invalid_permission":
        reason = "api_key_permissions: check that the API key permits sending from the selected domain."
    elif "quota" in name:
        reason = "email_quota_exceeded: check your Resend sending limits."
    elif status == 429:
        reason = "provider_rate_limited: wait before retrying and check Resend sending limits."
    elif status >= 500:
        reason = "provider_unavailable: retry later and check Resend service status."
    elif status in {400, 422}:
        reason = "invalid_email_request: check EMAIL_FROM and the recipient format in Resend Logs."
    else:
        reason = "request_rejected: inspect the response in Resend Logs for details."
    return f"Resend HTTP {status}; {reason}"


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
