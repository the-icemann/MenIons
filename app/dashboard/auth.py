"""Signing in to the dashboard: Google (the address must be in ADMIN_EMAILS), then a code from
an authenticator app. Sessions live in the database; the browser holds a random token in an
HttpOnly cookie and only its SHA-256 is stored, so a database leak can't be replayed."""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlparse

import httpx
from fastapi import Request
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models import AdminSession, AdminUser

log = logging.getLogger(__name__)

SESSION_COOKIE = "menions_admin"
STATE_COOKIE = "menions_oauth_state"
SESSION_HOURS = 12  # signed out after this, whatever happens
IDLE_HOURS = 2  # or after this long without opening a page
MAX_FAILED_CODES = 5
GOOGLE_AUTH = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"


class NeedsLogin(Exception):
    """Raised by the page guard; the app turns it into a redirect to the sign-in page."""

    def __init__(self, to: str = "/admin/login"):
        self.to = to


@dataclass
class Signed:
    session: AdminSession
    admin: AdminUser


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def secure_cookies() -> bool:
    return get_settings().public_base_url.startswith("https://")


def redirect_uri() -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/admin/auth/callback"


def allowed(email: str) -> bool:
    return email.strip().lower() in get_settings().admin_email_list


def is_owner(email: str) -> bool:
    """May take decisions on the dashboard. With no OWNER_EMAILS, every admin is an owner."""
    owners = get_settings().owner_email_list
    email = email.strip().lower()
    return email in owners if owners else allowed(email)


def dev_login_allowed() -> bool:
    """The typed-address sign-in, for a laptop without Google set up. Only when ENV is
    development AND the app's public address is this machine: a server left on the default
    ENV must never let someone who knows an admin's address in (they could then set up their
    own authenticator app for an account that hasn't one yet)."""
    host = (urlparse(get_settings().public_base_url).hostname or "").lower()
    return (
        get_settings().env == "development"
        and not google_configured()
        and host in ("localhost", "127.0.0.1", "::1")
    )


def google_configured() -> bool:
    s = get_settings()
    return bool(s.google_client_id and s.google_client_secret)


def google_login_url(state: str) -> str:
    query = {
        "client_id": get_settings().google_client_id,
        "redirect_uri": redirect_uri(),
        "response_type": "code",
        "scope": "openid email",
        "state": state,
        "prompt": "select_account",
    }
    return f"{GOOGLE_AUTH}?{urlencode(query)}"


def google_email(code: str) -> str | None:
    """Swap the code Google sent back for the person's verified address. The token comes
    straight from Google over TLS with our client secret, so its user info can be trusted."""
    s = get_settings()
    try:
        with httpx.Client(timeout=10) as client:
            token = client.post(GOOGLE_TOKEN, data={
                "code": code, "client_id": s.google_client_id, "client_secret": s.google_client_secret,
                "redirect_uri": redirect_uri(), "grant_type": "authorization_code",
            })  # fmt: skip
            token.raise_for_status()
            info = client.get(GOOGLE_USERINFO, headers={"Authorization": f"Bearer {token.json()['access_token']}"})
            info.raise_for_status()
            data = info.json()
    except (httpx.HTTPError, KeyError, ValueError):
        log.exception("Google sign-in failed")
        return None
    if not data.get("email_verified"):
        return None
    return str(data.get("email", "")).lower() or None


def start_session(session: Session, email: str, now: datetime) -> str:
    """A new browser session for an allowed address, before its authenticator code."""
    email = email.strip().lower()
    admin = session.execute(select(AdminUser).where(AdminUser.email == email)).scalar_one_or_none()
    if admin is None:
        admin = AdminUser(email=email, created_at=now)
        session.add(admin)
        session.flush()
    session.execute(delete(AdminSession).where(AdminSession.expires_at < now))
    token = secrets.token_urlsafe(32)
    session.add(AdminSession(
        token_hash=_hash(token), admin_id=admin.id, csrf_token=secrets.token_urlsafe(24),
        created_at=now, last_seen_at=now, expires_at=now + timedelta(hours=SESSION_HOURS),
    ))  # fmt: skip
    session.flush()
    return token


def current(session: Session, request: Request, now: datetime, touch: bool = True) -> Signed | None:
    """The browser's session if it is still valid (two-step or not), else None. touch=False for
    background checks (the notification badge), which must not keep an idle session alive."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return None
    row = session.execute(select(AdminSession).where(AdminSession.token_hash == _hash(token))).scalar_one_or_none()
    if row is None:
        return None
    admin = session.get(AdminUser, row.admin_id)
    if now >= row.expires_at or now - row.last_seen_at > timedelta(hours=IDLE_HOURS) or not allowed(admin.email):
        session.delete(row)
        session.flush()
        return None
    if touch:
        row.last_seen_at = now
    return Signed(row, admin)


def require(session: Session, request: Request, now: datetime, touch: bool = True) -> Signed:
    """The guard for every dashboard page: signed in with Google and the code."""
    signed = current(session, request, now, touch)
    if signed is None:
        raise NeedsLogin("/admin/login")
    if signed.session.mfa_at is None:
        raise NeedsLogin("/admin/2fa")
    return signed


def check_csrf(signed: Signed, token: str) -> bool:
    return bool(token) and hmac.compare_digest(token.encode(), signed.session.csrf_token.encode())


def sign_out(session: Session, request: Request) -> None:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        session.execute(delete(AdminSession).where(AdminSession.token_hash == _hash(token)))
        session.flush()


def reset_two_step(session: Session, email: str) -> bool:
    """For a lost phone: the person sets up a new authenticator app on their next sign-in.
    Run: python -m app.dashboard reset-2fa someone@example.com"""
    admin = session.execute(select(AdminUser).where(AdminUser.email == email.strip().lower())).scalar_one_or_none()
    if admin is None:
        return False
    admin.totp_secret = admin.totp_enabled_at = admin.totp_last_step = None
    session.execute(delete(AdminSession).where(AdminSession.admin_id == admin.id))
    session.flush()
    return True
