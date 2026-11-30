"""The GPS check-in page: GET /c/<token> shows it, the page reads the phone's location once
and POSTs it back. The token is the rider's one-time link from WhatsApp; it expires after a
few hours and works once. Browsers only give a location to pages served over HTTPS, so
PUBLIC_BASE_URL must be https in production.
"""

from __future__ import annotations

import math
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import shifts
from app.clock import utcnow
from app.config import get_settings
from app.db import get_session
from app.messaging import deliver, discard_outbox, outbox, take_outbox
from app.models import CheckIn

router = APIRouter()
_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
NO_STORE = {"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"}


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
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=409, headers=NO_STORE)
    accuracy = f" (accurate to about {round(position.accuracy)} m)" if position.accuracy is not None else ""
    outbox(session).text(rider.phone, f"📍 Checked in at {shifts.local_time(now)}{accuracy}. Have a good shift! 🛵")
    session.commit()
    deliver(session, take_outbox(session), now)
    return JSONResponse({"ok": True}, headers=NO_STORE)
