"""The GPS check-in page: GET /c/<token> shows it, the page reads the phone's location once
and POSTs it back. The token is the rider's one-time link from WhatsApp; it expires after a
few hours and works once. Browsers only give a location to pages served over HTTPS, so
PUBLIC_BASE_URL must be https in production.
"""

from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import parcels, shifts
from app.bots.common import local_phone
from app.clock import utcnow
from app.config import get_settings
from app.db import get_session
from app.messaging import deliver, discard_outbox, outbox, take_outbox
from app.models import CheckIn, Rider, Shift

router = APIRouter()
_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
NO_STORE = {"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"}


def _not_at_office(session: Session, ci: CheckIn, rider: Rider, now: datetime) -> None:
    """They said they're at the office but the phone says otherwise: no jobs until a check-in from
    the office. The office hears of it once per shift and can excuse them."""
    metres = shifts.office_distance_m(ci.lat, ci.lng)
    far = f"{metres / 1000:.1f} km" if metres >= 1000 else f"{metres} m"
    shift = session.get(Shift, ci.shift_id)
    fresh = shifts.create_check_in(session, rider, shift, now)
    outbox(session).text(
        rider.phone,
        f"📍 Your phone shows you about {far} from the office. Jobs start once you check in there. "
        f"When you arrive, open this new link:\n{shifts.check_in_link(fresh)}\n\nAlready there? Turn on GPS and try "
        "again outside, or ask the office to check you in.",
    )
    if not shifts.logged(session, "not_at_office", rider, str(shift.id)):
        shifts.notify_admins(
            session,
            f"📍 {rider.name} tapped *I'm at the office* but checked in about {far} away "
            f"(https://maps.google.com/?q={ci.lat},{ci.lng}).\nIf they are there: /checkin waive "
            f"{local_phone(rider.phone).replace(' ', '')}",
        )
        shifts.log(session, "not_at_office", now, rider=rider, shift=shift, key=str(shift.id), metres=metres)


class Position(BaseModel):
    lat: float
    lng: float
    accuracy: float | None = None


def _check_in(session: Session, token: str) -> CheckIn:
    ci = session.execute(select(CheckIn).where(CheckIn.token == token)).scalar_one_or_none() if token else None
    if ci is None:
        raise HTTPException(status_code=404, detail="Not found")
    return ci


@router.get("/c/{token}", response_class=HTMLResponse)
def check_in_page(request: Request, token: str, session: Session = Depends(get_session)):
    ci = _check_in(session, token)
    state = "done" if ci.done_at else ("expired" if utcnow() >= ci.expires_at else "open")
    return _templates.TemplateResponse(
        request, "checkin.html", {"state": state, "company": get_settings().company_name}, headers=NO_STORE
    )


# What the check-in page knows how to explain (templates/checkin.html).
REFUSAL_CODES = ("already_done", "expired", "bad_position")


@router.post("/c/{token}")
def check_in_submit(token: str, position: Position, session: Session = Depends(get_session)):
    if not all(math.isfinite(v) for v in (position.lat, position.lng, position.accuracy or 0)):
        return JSONResponse({"ok": False, "error": "bad_position"}, status_code=400, headers=NO_STORE)
    discard_outbox(session)
    ci = session.execute(select(CheckIn).where(CheckIn.token == token).with_for_update()).scalar_one_or_none()
    if ci is None:
        raise HTTPException(status_code=404, detail="Not found")
    now = utcnow()
    try:
        rider = shifts.record_check_in(session, ci, position.lat, position.lng, position.accuracy, now)
    except shifts.CheckInRefused as exc:
        session.commit()  # nothing was changed; releases the row lock
        # Only a known code reaches the browser, never an exception's text.
        code = next((c for c in REFUSAL_CODES if exc.args and exc.args[0] == c), "refused")
        return JSONResponse({"ok": False, "error": code}, status_code=409, headers=NO_STORE)
    if ci.purpose in ("arrival", "parcel_return"):
        parcels.record(session, ci, rider, now)
        session.commit()
        deliver(session, take_outbox(session), now)
        return JSONResponse({"ok": True}, headers=NO_STORE)
    if ci.at_office is False:
        _not_at_office(session, ci, rider, now)
        session.commit()
        deliver(session, take_outbox(session), now)
        return JSONResponse({"ok": True, "away": True}, headers=NO_STORE)
    accuracy = f" (accurate to about {round(position.accuracy)} m)" if position.accuracy is not None else ""
    thanks = "Have a good shift! 🛵" if ci.purpose == "shift_start" else "Thank you."
    outbox(session).text(rider.phone, f"📍 Checked in at {shifts.local_time(now)}{accuracy}. {thanks}")
    session.commit()
    deliver(session, take_outbox(session), now)
    return JSONResponse({"ok": True}, headers=NO_STORE)
