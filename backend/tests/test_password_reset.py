import logging
import re
from datetime import timedelta
from email import policy
from email.parser import BytesParser
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.core.security import hash_token, verify_password
from app.db.base import utcnow
from app.models import PasswordResetToken, User
from app.services import mail
from tests.conftest import PASSWORD

NEW_PASSWORD = "a-new-long-private-password"


@pytest.fixture
def mailbox(monkeypatch):
    messages = []
    monkeypatch.setattr(
        mail, "send_account_email", lambda recipient, subject, body: messages.append((recipient, subject, body))
    )
    return messages


def request_link(client, api, mailbox, email="user@test.io"):
    response = client.post(f"{api}/auth/forgot-password", json={"email": email})
    assert response.status_code == 202, response.text
    return re.search(r"#token=([A-Za-z0-9_-]+)", mailbox[-1][2]).group(1)


def reset(client, api, token, password=NEW_PASSWORD):
    return client.post(f"{api}/auth/reset-password", json={"token": token, "new_password": password})


def login(client, api, password=PASSWORD):
    return client.post(f"{api}/auth/login", data={"username": "user@test.io", "password": password})


def test_request_is_generic_and_does_not_change_password(client, api, mailbox):
    known = client.post(f"{api}/auth/forgot-password", json={"email": "user@test.io"})
    unknown = client.post(f"{api}/auth/forgot-password", json={"email": "missing@test.io"})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert set(known.json()) == {"message"}
    assert len(mailbox) == 1
    assert login(client, api).status_code == 200


def test_only_a_hash_is_stored_and_link_uses_trusted_origin(client, api, mailbox, db):
    token = request_link(client, api, mailbox, "USER@TEST.IO")
    stored = db.scalar(select(PasswordResetToken))
    assert stored.token_hash == hash_token(token)
    assert stored.token_hash != token
    assert timedelta(minutes=29) < stored.expires_at - utcnow() <= timedelta(minutes=30)
    assert f"https://support.example/reset-password#token={token}" in mailbox[0][2]
    assert token not in str(client.get(f"{api}/auth/me").json())


def test_host_header_cannot_replace_the_reset_origin(client, api, mailbox):
    response = client.post(
        f"{api}/auth/forgot-password", json={"email": "user@test.io"}, headers={"Host": "untrusted.invalid"}
    )
    assert response.status_code == 202
    assert "https://support.example/reset-password#token=" in mailbox[0][2]
    assert "untrusted.invalid" not in mailbox[0][2]


def test_reset_changes_password_without_automatically_signing_in(client, api, mailbox):
    token = request_link(client, api, mailbox)
    response = reset(client, api, token)
    assert response.status_code == 200
    assert set(response.json()) == {"message"}
    assert login(client, api).status_code == 401
    assert login(client, api, NEW_PASSWORD).status_code == 200
    assert len(mailbox) == 2
    assert "password was changed" in mailbox[-1][1]
    assert NEW_PASSWORD not in mailbox[-1][2]


def test_reset_revokes_access_and_refresh_tokens_immediately(client, api, mailbox):
    response = login(client, api)
    access = response.json()["access_token"]
    refresh = client.cookies["refresh_token"]
    token = request_link(client, api, mailbox)
    assert reset(client, api, token).status_code == 200
    assert "refresh_token" not in client.cookies
    assert client.get(f"{api}/auth/me", headers={"Authorization": f"Bearer {access}"}).status_code == 401
    client.cookies.set("refresh_token", refresh, path=f"{api}/auth")
    assert client.post(f"{api}/auth/refresh").status_code == 401


def test_used_link_cannot_be_replayed(client, api, mailbox, db):
    token = request_link(client, api, mailbox)
    assert reset(client, api, token).status_code == 200
    assert reset(client, api, token, "another-different-password").status_code == 400
    user = db.scalar(select(User).where(User.email == "user@test.io"))
    assert verify_password(NEW_PASSWORD, user.password_hash)


def test_expired_link_is_refused(client, api, mailbox, db):
    token = request_link(client, api, mailbox)
    stored = db.scalar(select(PasswordResetToken))
    stored.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    assert reset(client, api, token).status_code == 400
    assert login(client, api).status_code == 200


def test_invalid_and_expired_links_have_the_same_error(client, api, mailbox, db):
    token = request_link(client, api, mailbox)
    stored = db.scalar(select(PasswordResetToken))
    stored.expires_at = utcnow() - timedelta(seconds=1)
    db.commit()
    assert reset(client, api, token).json() == reset(client, api, "x" * 64).json()


def test_short_password_does_not_consume_a_valid_link(client, api, mailbox):
    token = request_link(client, api, mailbox)
    assert reset(client, api, token, "short").status_code == 422
    assert reset(client, api, token).status_code == 200


def test_request_cooldown_prevents_repeated_emails(client, api, mailbox):
    request_link(client, api, mailbox)
    assert client.post(f"{api}/auth/forgot-password", json={"email": "user@test.io"}).status_code == 202
    assert len(mailbox) == 1


def test_new_link_invalidates_the_previous_link(client, api, mailbox, db):
    first = request_link(client, api, mailbox)
    stored = db.scalar(select(PasswordResetToken))
    stored.created_at = utcnow() - timedelta(minutes=2)
    db.commit()
    second = request_link(client, api, mailbox)
    assert first != second
    assert reset(client, api, first).status_code == 400
    assert reset(client, api, second).status_code == 200


def test_password_change_invalidates_outstanding_reset_links(client, api, mailbox):
    signed_in = login(client, api)
    token = request_link(client, api, mailbox)
    response = client.post(
        f"{api}/auth/me/password",
        headers={"Authorization": f"Bearer {signed_in.json()['access_token']}"},
        json={"current_password": PASSWORD, "new_password": NEW_PASSWORD},
    )
    assert response.status_code == 204
    assert reset(client, api, token, "yet-another-password-value").status_code == 400


def test_inactive_account_gets_no_link(client, api, mailbox, db):
    user = db.scalar(select(User).where(User.email == "user@test.io"))
    user.is_active = False
    db.commit()
    response = client.post(f"{api}/auth/forgot-password", json={"email": user.email})
    assert response.status_code == 202
    assert not mailbox


def test_shared_demo_account_cannot_be_reset(client, api, mailbox):
    assert client.post(f"{api}/auth/demo").status_code == 200
    response = client.post(f"{api}/auth/forgot-password", json={"email": get_settings().demo_account_email})
    assert response.status_code == 202
    assert not mailbox


def test_deactivation_after_request_stops_reset(client, api, mailbox, db):
    token = request_link(client, api, mailbox)
    user = db.scalar(select(User).where(User.email == "user@test.io"))
    user.is_active = False
    db.commit()
    assert reset(client, api, token).status_code == 400


def test_requests_are_rate_limited(client, api, mailbox):
    from app.api.rate_limit import limiter

    limiter.enabled = True
    limiter.reset()
    try:
        codes = [
            client.post(f"{api}/auth/forgot-password", json={"email": "missing@test.io"}).status_code for _ in range(7)
        ]
    finally:
        limiter.enabled = False
    assert codes[0] == 202
    assert 429 in codes


def test_unconfigured_production_email_is_unavailable_for_every_address(client, api, monkeypatch):
    monkeypatch.setattr(get_settings(), "environment", "production")
    for email in ("user@test.io", "missing@test.io"):
        response = client.post(f"{api}/auth/forgot-password", json={"email": email})
        assert response.status_code == 503


@pytest.mark.parametrize(
    "base", ["https://user:password@support.example", "http://support.example", "https://support.example/?next=bad"]
)
def test_unsafe_production_base_url_is_refused(monkeypatch, base):
    settings = get_settings()
    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "smtp_host", "smtp.example")
    monkeypatch.setattr(settings, "app_base_url", base)
    with pytest.raises(Exception, match="unavailable"):
        mail.reset_base_url()


def test_local_outbox_is_an_email_file_and_has_no_public_endpoint(client, api, tmp_path, monkeypatch):
    monkeypatch.setattr(get_settings(), "password_reset_outbox_dir", tmp_path)
    response = client.post(f"{api}/auth/forgot-password", json={"email": "user@test.io"})
    assert response.status_code == 202
    messages = list(tmp_path.glob("*.eml"))
    assert len(messages) == 1
    message = BytesParser(policy=policy.default).parsebytes(messages[0].read_bytes())
    assert message["To"] == "user@test.io"
    assert "#token=" in message.get_content()
    assert client.get(f"{api}/auth/outbox").status_code == 404


def test_resend_delivery_uses_https_and_the_configured_sender(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "email_provider", "resend")
    monkeypatch.setattr(settings, "resend_api_key", "test-email-api-key")
    monkeypatch.setattr(settings, "email_from", "Support <support@example.org>")
    client = MagicMock()
    context = MagicMock()
    context.__enter__.return_value = client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: context)
    mail.send_account_email("user@test.io", "Reset password", "A private link")
    args, kwargs = client.post.call_args
    assert args == ("https://api.resend.com/emails",)
    assert kwargs["json"]["from"] == "Support <support@example.org>"
    assert kwargs["json"]["to"] == ["user@test.io"]
    client.post.return_value.raise_for_status.assert_called_once()


@pytest.mark.parametrize(
    ("status", "payload", "reason"),
    [
        (401, {"name": "validation_error", "message": "API key is invalid"}, "api_key_invalid"),
        (
            403,
            {
                "name": "validation_error",
                "message": "You can only send testing emails to your own email address (private@test.io).",
            },
            "test_recipient_not_allowed",
        ),
        (
            403,
            {"name": "validation_error", "message": "The private.test domain is not verified."},
            "sender_domain_not_verified",
        ),
        (403, {"name": "suspended_api_key"}, "api_key_inactive"),
        (403, {"name": "invalid_permission"}, "api_key_permissions"),
        (429, {"name": "daily_quota_exceeded"}, "email_quota_exceeded"),
        (429, {"name": "rate_limit_exceeded"}, "provider_rate_limited"),
        (503, {"name": "service_unavailable"}, "provider_unavailable"),
        (422, {"name": "validation_error", "message": "invalid recipient private@test.io"}, "invalid_email_request"),
        (403, {"name": "unknown_private_code", "message": "private@test.io secret-reset-token"}, "request_rejected"),
        (403, ["private@test.io", "secret-reset-token"], "request_rejected"),
    ],
)
def test_provider_diagnostics_explain_errors_without_private_data(status, payload, reason):
    response = httpx.Response(status, json=payload)
    summary = mail.resend_error_summary(response)
    assert f"HTTP {status}" in summary
    assert reason in summary
    for private in ("private@test.io", "private.test", "secret-reset-token", "unknown_private_code"):
        assert private not in summary


def test_non_json_provider_errors_are_safe():
    summary = mail.resend_error_summary(httpx.Response(502, text="private-error-page secret-reset-token"))
    assert "provider_unavailable" in summary
    assert "secret-reset-token" not in summary


def test_failed_delivery_logs_useful_reason_but_keep_response_generic(client, api, monkeypatch, caplog):
    response = httpx.Response(
        403,
        json={
            "name": "validation_error",
            "message": "You can only send testing emails to your own email address (private@test.io). secret-reset-token",
        },
        request=httpx.Request(
            "POST", "https://api.resend.com/emails", headers={"Authorization": "Bearer secret-api-key"}
        ),
    )

    def reject(*args):
        response.raise_for_status()

    monkeypatch.setattr(mail, "send_account_email", reject)
    # Test migration setup disables preexisting loggers; application startup
    # replaces root handlers. Enable and capture this logger explicitly.
    logger = logging.getLogger("app.services.auth")
    monkeypatch.setattr(logger, "disabled", False)
    logger.addHandler(caplog.handler)
    try:
        result = client.post(f"{api}/auth/forgot-password", json={"email": "user@test.io"})
    finally:
        logger.removeHandler(caplog.handler)
    assert result.status_code == 202
    assert set(result.json()) == {"message"}
    records = [record.getMessage() for record in caplog.records if record.name == "app.services.auth"]
    assert any("HTTP 403" in record and "test_recipient_not_allowed" in record for record in records)
    assert not any(
        private in record
        for record in records
        for private in ("private@test.io", "secret-reset-token", "secret-api-key")
    )
