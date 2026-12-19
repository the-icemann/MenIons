"""Sign-ups from menions.com: people who want to start as a shop or a rider.

The website's sign-up function (on Vercel) posts here with the shared SIGNUP_SECRET. While the bot
answers on Kapso's sandbox, only numbers activated by hand can reach it: an admin adds the number
a session in Kapso, pastes its Open WhatsApp link (or code) on the dashboard, and sends the person a
ready-made WhatsApp message with that one-tap link. The sign-up is marked activated as soon as they write to the bot.
"""

from __future__ import annotations

import hmac
import logging
import re
from datetime import datetime
from urllib.parse import parse_qs, quote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.config import get_settings
from app.db import get_session
from app.messaging import deliver, take_outbox
from app.models import Merchant, Rider, Signup, SignupStatus
from app.phones import InvalidPhone, normalize_phone

log = logging.getLogger(__name__)
router = APIRouter()

OPEN = (SignupStatus.NEW, SignupStatus.CODE_SENT)
SAVE_AS = "Menions services"
CODE = re.compile(r"^[A-Za-z0-9]{4,12}$")
WHATSAPP_HOSTS = {"wa.me", "api.whatsapp.com", "whatsapp.com", "www.whatsapp.com", "web.whatsapp.com"}


def activation_text(pasted: str) -> str | None:
    """What the person must send Kapso to activate, from the pasted Open WhatsApp link or a bare code.

    Kapso's sandbox codes are case-sensitive, so the text is kept exactly as given. Returns None
    when it isn't a code, or is a WhatsApp link to a number other than the bot's.
    """
    pasted = pasted.strip()
    if CODE.match(pasted):
        return pasted
    url = urlsplit(pasted if "://" in pasted else f"https://{pasted}")
    if (url.hostname or "").lower() not in WHATSAPP_HOSTS:
        return None
    query = parse_qs(url.query)
    to = (query.get("phone") or [url.path.strip("/")])[0]  # api.whatsapp.com/send?phone= or wa.me/<number>
    if re.sub(r"\D", "", to) != bot_number():
        return None
    text = (query.get("text") or [""])[0].strip()
    return text if 0 < len(text) <= 500 else None


class SignupIn(BaseModel):
    kind: str = Field(pattern="^(shop|rider)$")
    name: str = Field(min_length=2, max_length=80)
    phone: str = Field(min_length=9, max_length=20)
    shop_name: str | None = Field(default=None, max_length=80)
    sells: str | None = Field(default=None, max_length=120)
    area: str | None = Field(default=None, max_length=80)
    agreed: bool


def local_display(phone: str) -> str:
    """+256772123456 -> 0772 123456."""
    return f"0{phone[4:7]} {phone[7:]}" if phone.startswith("+256") and len(phone) == 13 else phone


def _clean(value: str | None) -> str | None:
    value = " ".join((value or "").split())
    return value or None


def bot_number() -> str:
    """The bot's number as digits (2567... or the sandbox's 569...)."""
    return re.sub(r"\D", "", get_settings().whatsapp_display_number)


def pretty_bot_number() -> str:
    digits = bot_number()
    if digits.startswith("569") and len(digits) == 11:  # Kapso's sandbox: +56 9 2040 3095
        return f"+56 9 {digits[3:7]} {digits[7:]}"
    if digits.startswith("256") and len(digits) == 12:
        return f"+256 {digits[3:6]} {digits[6:]}"
    return f"+{digits}" if digits else "our WhatsApp number"


def activation_message(signup: Signup) -> str:
    """What the admin sends the person from their own WhatsApp, with the code in a one-tap link."""
    first = signup.name.split()[0]
    number = pretty_bot_number()
    then = "register your shop" if signup.kind == "shop" else "apply as a rider"
    return (
        f"Hi {first}, welcome to Menions! 👋\n\n"
        f"For now our WhatsApp channel is *{number}*. It's run by our provider, Kapso, while Meta verifies "
        "our own Ugandan number.\n\n"
        f"1. Save {number} in your contacts as *{SAVE_AS}*.\n"
        f"2. Within 15 minutes, tap this link and send the message:\n"
        f"https://wa.me/{bot_number()}?text={quote(signup.code or '')}\n"
        f"3. Then send *hi* to {then}.\n\n"
        "We'll let you know when we move to our own number."
    )


def send_link(signup: Signup) -> str:
    """Opens WhatsApp on the admin's phone, to the person, with the activation message typed in."""
    return f"https://wa.me/{signup.phone.lstrip('+')}?text={quote(activation_message(signup))}"


def channel_note() -> str:
    """Added to the bot's first message while it runs on the sandbox."""
    if not get_settings().whatsapp_sandbox:
        return ""
    return (
        f"\n\n📌 Please save this number as *{SAVE_AS}*: it's our WhatsApp channel until our own number "
        "is verified. We'll tell you when we move."
    )


def note_activity(session: Session, phone: str, at: datetime) -> None:
    """Someone wrote to the bot: an open sign-up for their number is now activated."""
    for signup in session.execute(
        select(Signup).where(Signup.phone == phone, Signup.status.in_(OPEN))
    ).scalars():  # fmt: skip
        signup.status, signup.activated_at = SignupStatus.ACTIVATED, at


def open_count(session: Session) -> int:
    return len(session.execute(select(Signup.id).where(Signup.status.in_(OPEN))).all())


def _authorised(request: Request) -> bool:
    # Pasted secrets often carry a trailing newline or space: ignore that on both sides.
    secret = get_settings().signup_secret.strip()
    given = request.headers.get("x-signup-secret", "").strip()
    return bool(secret) and hmac.compare_digest(given.encode(), secret.encode())


@router.post("/signups")
def create_signup(body: SignupIn, request: Request, session: Session = Depends(get_session)):
    if not _authorised(request):
        raise HTTPException(status_code=401, detail="Not allowed")
    if not body.agreed:
        return JSONResponse({"status": "error", "error": "agreement_needed"}, status_code=422)
    try:
        phone = normalize_phone(body.phone)
    except InvalidPhone:
        return JSONResponse({"status": "error", "error": "phone"}, status_code=422)
    if body.kind == "shop" and not _clean(body.shop_name):
        return JSONResponse({"status": "error", "error": "shop_name"}, status_code=422)

    known = (
        session.execute(select(Merchant.id).where(Merchant.phone == phone)).scalar()
        or session.execute(select(Rider.id).where(Rider.phone == phone)).scalar()
    )
    if known:
        return {"status": "known"}

    now = utcnow()
    signup = session.execute(select(Signup).where(Signup.phone == phone, Signup.status.in_(OPEN))).scalar()
    fresh = signup is None
    if fresh:
        signup = Signup(phone=phone, created_at=now, status=SignupStatus.NEW)
        session.add(signup)
    signup.kind, signup.name = body.kind, _clean(body.name)
    signup.shop_name = _clean(body.shop_name) if body.kind == "shop" else None
    signup.sells, signup.area, signup.agreed_at = _clean(body.sells), _clean(body.area), now
    session.flush()
    if fresh:
        from app.bots.effects import notify_admins  # the bots import much of the app

        what = f"shop: {signup.shop_name}" if signup.kind == "shop" else "rider"
        notify_admins(
            session,
            f"🆕 Website sign-up ({what}): {signup.name}, {local_display(phone)}"
            f"{', ' + signup.area if signup.area else ''}. "
            f"Activate them: {get_settings().public_base_url}/admin/signups",
        )
    session.commit()
    deliver(session, take_outbox(session), now)
    return {"status": "ok"}
