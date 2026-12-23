import hmac
import logging
import secrets
import uuid
from datetime import timedelta

import httpx
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.enums import Role
from app.core.security import (
    create_access_token,
    hash_password,
    hash_token,
    needs_rehash,
    new_refresh_token,
    verify_password,
)
from app.db.base import utcnow
from app.db.session import new_session
from app.models import PasswordResetToken, RefreshToken, User
from app.services import audit, mail, notifications
from app.services.errors import Conflict, Forbidden, ServiceError

logger = logging.getLogger(__name__)
INVALID_RESET = "This reset link is invalid or has expired. Please request a new one."


class InvalidCredentials(ServiceError):
    status_code = 401


def _is_admin_code(code: str) -> bool:
    expected = get_settings().admin_signup_code
    return bool(expected) and hmac.compare_digest(code.encode(), expected.encode())


def is_demo(user: User) -> bool:
    return user.email == get_settings().demo_account_email


def demo_account(db: Session) -> User:
    """The shared read-only visitor. It is created on first use with a password nobody
    knows, so the demo button is the only way in, and a database reset needs no extra step."""
    email = get_settings().demo_account_email
    user = db.scalar(select(User).where(User.email == email))
    if user is None:
        user = User(
            email=email,
            full_name="Demo visitor",
            password_hash=hash_password(secrets.token_urlsafe(32)),
            role=Role.MANAGER,
        )
        db.add(user)
        try:
            db.flush()
            notifications.copy_busiest_manager_inbox(db, user)
        except IntegrityError:
            db.rollback()  # another visitor created it at the same moment
            user = db.scalar(select(User).where(User.email == email))
    if user is None or not user.is_active:
        raise InvalidCredentials("The demo account is unavailable")
    audit.record(db, "auth.demo_login", user)
    return user


def register(db: Session, email: str, full_name: str, password: str, admin_code: str | None = None) -> User:
    """Self-service sign-up creates a requester. Only the secret access code creates an
    admin, so a public site never lets a stranger hand themselves control of it."""
    if email.lower() == get_settings().demo_account_email:
        raise Conflict("Email already registered")
    if admin_code is not None and not _is_admin_code(admin_code):
        audit.record(db, "auth.admin_signup_denied", email=email[:255])
        db.commit()
        raise Forbidden("That admin access code is not valid")
    user = User(
        email=email.lower(),
        full_name=full_name,
        password_hash=hash_password(password),
        role=Role.ADMIN if admin_code is not None else Role.REQUESTER,
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise Conflict("Email already registered") from exc
    audit.record(db, "auth.registered", user, role=user.role)
    return user


def authenticate(db: Session, email: str, password: str) -> User:
    user = db.scalar(select(User).where(User.email == email.lower().strip()).with_for_update())
    if not verify_password(password, user.password_hash if user else None) or user is None:
        audit.record(db, "auth.login_failed", email=email[:255])
        db.commit()
        raise InvalidCredentials("Incorrect email or password")
    if not user.is_active:
        raise InvalidCredentials("Incorrect email or password")
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    audit.record(db, "auth.login", user)
    return user


def issue_tokens(db: Session, user: User, family_id: str | None = None) -> tuple[str, int, str]:
    access, expires_in = create_access_token(user.id, user.role, user.auth_version)
    raw_refresh, token_hash = new_refresh_token()
    db.add(
        RefreshToken(
            user_id=user.id,
            family_id=family_id or uuid.uuid4().hex,
            token_hash=token_hash,
            expires_at=utcnow() + timedelta(days=get_settings().refresh_token_days),
        )
    )
    db.commit()
    return access, expires_in, raw_refresh


def rotate_refresh_token(db: Session, raw_token: str) -> tuple[User, tuple[str, int, str]]:
    token_hash = hash_token(raw_token)
    stored = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == token_hash))
    if stored is None:
        raise InvalidCredentials("Invalid refresh token")
    # Match reset/login lock ordering, so a racing refresh cannot restore a
    # session after a password reset has revoked it.
    user = db.scalar(
        select(User).where(User.id == stored.user_id).with_for_update().execution_options(populate_existing=True)
    )
    stored = db.scalar(
        select(RefreshToken)
        .where(RefreshToken.token_hash == token_hash)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if stored is None or user is None or not user.is_active:
        raise InvalidCredentials("Invalid refresh token")
    if stored.revoked_at is not None:
        # A rotated token was replayed, so it may be stolen: end the whole session.
        revoke_family(db, stored.family_id)
        audit.record(db, "auth.refresh_reuse_detected", incident_id=None, user_id=stored.user_id)
        db.commit()
        raise InvalidCredentials("Invalid refresh token")
    if stored.expires_at < utcnow():
        raise InvalidCredentials("Refresh token expired")
    stored.revoked_at = utcnow()
    return user, issue_tokens(db, user, stored.family_id)


def revoke_family(db: Session, family_id: str) -> None:
    db.execute(
        update(RefreshToken)
        .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )


def logout(db: Session, raw_token: str | None) -> None:
    if not raw_token:
        return
    stored = db.scalar(select(RefreshToken).where(RefreshToken.token_hash == hash_token(raw_token)))
    if stored is not None:
        revoke_family(db, stored.family_id)
        db.commit()


def change_password(db: Session, user: User, current: str, new: str) -> None:
    user = db.scalar(select(User).where(User.id == user.id).with_for_update().execution_options(populate_existing=True))
    if not verify_password(current, user.password_hash):
        raise InvalidCredentials("Current password is incorrect")
    _replace_password(db, user, new)
    audit.record(db, "auth.password_changed", user)
    db.commit()


def _replace_password(db: Session, user: User, new: str) -> None:
    user.password_hash = hash_password(new)
    user.auth_version += 1
    now = utcnow()
    db.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    db.execute(
        update(PasswordResetToken)
        .where(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None))
        .values(used_at=now)
    )


def request_password_reset(db: Session, email: str) -> tuple[str, str] | None:
    """Called after the generic response is sent. Serialize requests per account."""
    settings = get_settings()
    user = db.scalar(select(User).where(User.email == email.strip().lower()).with_for_update())
    if user is None or not user.is_active or is_demo(user):
        return None
    now = utcnow()
    recent = db.scalar(
        select(PasswordResetToken.id)
        .where(
            PasswordResetToken.user_id == user.id,
            PasswordResetToken.created_at > now - timedelta(seconds=settings.password_reset_cooldown_seconds),
        )
        .limit(1)
    )
    if recent is not None:
        return None
    raw = secrets.token_urlsafe(48)
    db.execute(
        update(PasswordResetToken)
        .where(PasswordResetToken.user_id == user.id, PasswordResetToken.used_at.is_(None))
        .values(used_at=now)
    )
    db.add(
        PasswordResetToken(
            user_id=user.id,
            token_hash=hash_token(raw),
            auth_version=user.auth_version,
            created_at=now,
            expires_at=now + timedelta(minutes=settings.password_reset_minutes),
        )
    )
    audit.record(db, "auth.password_reset_requested", user)
    recipient = user.email
    db.commit()
    return recipient, raw


def deliver_password_reset(email: str) -> None:
    """No mail I/O in the response, and no token/email content in error logs."""
    try:
        base = mail.reset_base_url()
        with new_session() as db:
            delivery = request_password_reset(db, email)
        if delivery is None:
            return
        recipient, raw = delivery
        link = f"{base}/reset-password#token={raw}"
        mail.send_account_email(
            recipient,
            "Reset your Incident Platform password",
            "We received a request to reset your Incident Platform password.\n\n"
            f"Open this link to choose a new password:\n{link}\n\n"
            f"This link expires in {get_settings().password_reset_minutes} minutes and works once.\n"
            "If you did not request this, you can ignore this email. Your password has not changed.\n",
        )
        logger.info(
            "Password reset email accepted for delivery"
            if mail.configured()
            else "Password reset email saved to local outbox"
        )
    except httpx.HTTPStatusError as exc:
        logger.error("Password reset email delivery failed: %s", mail.resend_error_summary(exc.response))
    except Exception as exc:
        logger.error("Password reset email delivery failed (%s)", type(exc).__name__)


def reset_password(db: Session, raw: str, new: str) -> str:
    token = db.scalar(select(PasswordResetToken).where(PasswordResetToken.token_hash == hash_token(raw)))
    if token is None:
        raise ServiceError(INVALID_RESET)
    # Lock the user first in every password operation to prevent concurrent reuse
    # or a request racing with another reset/password change.
    user = db.scalar(
        select(User).where(User.id == token.user_id).with_for_update().execution_options(populate_existing=True)
    )
    if user is None or not user.is_active or is_demo(user):
        raise ServiceError(INVALID_RESET)
    claimed = db.execute(
        update(PasswordResetToken)
        .where(
            PasswordResetToken.id == token.id,
            PasswordResetToken.used_at.is_(None),
            PasswordResetToken.expires_at > utcnow(),
            PasswordResetToken.auth_version == user.auth_version,
        )
        .values(used_at=utcnow())
        .returning(PasswordResetToken.id)
    ).scalar_one_or_none()
    if claimed is None:
        raise ServiceError(INVALID_RESET)
    _replace_password(db, user, new)
    audit.record(db, "auth.password_reset_completed", user)
    recipient = user.email
    db.commit()
    return recipient


def deliver_reset_confirmation(recipient: str) -> None:
    try:
        mail.send_account_email(
            recipient,
            "Your Incident Platform password was changed",
            "Your password was reset successfully. All previous sessions were signed out.\n\n"
            "You can now sign in with your new password.\n"
            "If you did not make this change, contact your administrator immediately.\n",
        )
    except httpx.HTTPStatusError as exc:
        logger.error("Password reset confirmation delivery failed: %s", mail.resend_error_summary(exc.response))
    except Exception as exc:
        logger.error("Password reset confirmation delivery failed (%s)", type(exc).__name__)
