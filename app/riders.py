"""Rider applications and approval, and the admin review page (GET /a/<id>?k=...).

Anyone can apply on WhatsApp (app/bots/apply.py). Nothing is offered to them until an admin
has looked at the documents and photos and sent /rider approve PHONE, which creates (or
reactivates) the Rider row with the documents recorded as checked by that admin.
"""

from __future__ import annotations

import hmac
import re
import secrets
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import shifts
from app.clock import format_kampala
from app.config import get_settings
from app.db import get_session
from app.models import ApplicationStatus, Rider, RiderApplication

NIN = re.compile(r"^[A-Z0-9]{14}$")
PERMIT = re.compile(r"^[A-Z0-9/-]{4,32}$")
PLATE = re.compile(r"^U[A-Z0-9]{4,9}$")  # a bike's plate (/bike add): old (UFA123B) and new digital
# What approving moves from the application to the rider, the one copy kept of them.
MOVED_ON_APPROVAL = ("permit_number", "national_id", "home_area", "guarantor_name", "guarantor_phone")
PHOTO_KINDS = {"permit": "Driving permit", "id": "National ID", "selfie": "Selfie", "lc1": "LC1 letter"}


def clean(raw: str) -> str:
    return re.sub(r"\s", "", raw).upper()


class ApplicationError(Exception):
    pass


def open_application(session: Session, phone: str) -> RiderApplication | None:
    return session.execute(
        select(RiderApplication).where(
            RiderApplication.phone == phone, RiderApplication.status == ApplicationStatus.SUBMITTED
        )
    ).scalar_one_or_none()


def latest_approved(session: Session, phone: str) -> RiderApplication | None:
    return (
        session.execute(
            select(RiderApplication)
            .where(RiderApplication.phone == phone, RiderApplication.status == ApplicationStatus.APPROVED)
            .order_by(RiderApplication.id.desc())
        )
        .scalars()
        .first()
    )


def details_of(session: Session, app: RiderApplication) -> RiderApplication | Rider:
    """Where an application's permit, NIN, home area and guarantor are: on the application until
    it is approved, then on the rider it became."""
    if app.status == ApplicationStatus.APPROVED:
        rider = session.execute(select(Rider).where(Rider.phone == app.phone)).scalar_one_or_none()
        if rider is not None:
            return rider
    return app


def review_link(app: RiderApplication) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/a/{app.id}?k={app.review_token}"


def submit(session: Session, phone: str, details: dict, at: datetime) -> RiderApplication:
    app = RiderApplication(
        phone=phone,
        status=ApplicationStatus.SUBMITTED,
        name=details["name"],
        permit_number=details["permit"],
        national_id=details["nin"],
        home_area=details["home_area"],
        guarantor_name=details["guarantor_name"],
        guarantor_phone=details["guarantor_phone"],
        photos=details["photos"],
        privacy_accepted_at=datetime.fromisoformat(details["privacy_at"]),
        submitted_at=at,
        review_token=secrets.token_urlsafe(24),
    )
    session.add(app)
    session.flush()
    shifts.log(session, "rider_applied", at, actor="applicant", application_id=app.id)
    return app


def approve(session: Session, app: RiderApplication, admin: str, at: datetime) -> Rider:
    if app.status != ApplicationStatus.SUBMITTED:
        raise ApplicationError(f"that application is already {app.status.lower()}")
    rider = session.execute(select(Rider).where(Rider.phone == app.phone)).scalar_one_or_none()
    if rider is None:
        rider = Rider(phone=app.phone, name=app.name, on_shift=False, active=True)
        session.add(rider)
    rider.name, rider.active = app.name, True
    for field in MOVED_ON_APPROVAL:  # handed over, not copied: the rider holds the one copy
        setattr(rider, field, getattr(app, field))
        setattr(app, field, None)
    rider.documents_checked_at, rider.documents_checked_by = at, admin
    rider.privacy_accepted_at = app.privacy_accepted_at
    app.status, app.decided_at, app.decided_by = ApplicationStatus.APPROVED, at, admin
    session.flush()
    shifts.log(session, "rider_approved", at, rider=rider, actor="admin", actor_id=admin, application_id=app.id)
    return rider


def reject(session: Session, app: RiderApplication, admin: str, reason: str, at: datetime) -> None:
    if app.status != ApplicationStatus.SUBMITTED:
        raise ApplicationError(f"that application is already {app.status.lower()}")
    app.status, app.decided_at, app.decided_by, app.reason = ApplicationStatus.REJECTED, at, admin, reason
    session.flush()
    shifts.log(session, "rider_rejected", at, actor="admin", actor_id=admin, application_id=app.id)


def tell_applicant(session: Session, app: RiderApplication, rider: Rider | None) -> None:
    """Tell the applicant the decision (rider: approved; None: turned down, with the reason)."""
    from app.bots.common import box

    if rider is not None:
        box(session).text(
            app.phone,
            f"🎉 You're approved as a Menions rider, {rider.name}! The office will put you on the roster with a bike. "
            "After that you'll get a message here an hour before each shift: tap *I'm at the office* when you "
            "arrive, and your shift starts.",
        )
    else:
        box(session).text(
            app.phone, f"Sorry, we can't take your rider application right now: {app.reason}"
        )


# --- The review page --------------------------------------------------------------------------

router = APIRouter()
_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
NO_STORE = {"Cache-Control": "private, no-store", "X-Robots-Tag": "noindex", "Referrer-Policy": "no-referrer"}


def _authorised(session: Session, app_id: int, k: str) -> RiderApplication:
    app = session.get(RiderApplication, app_id)
    if app is None or not k or not hmac.compare_digest(k.encode(), app.review_token.encode()):
        raise HTTPException(status_code=404, detail="Not found")
    return app


@router.get("/a/{app_id}", response_class=HTMLResponse)
def review_page(request: Request, app_id: int, k: str = Query(default=""), session: Session = Depends(get_session)):
    app = _authorised(session, app_id, k)
    photos = [(kind, label) for kind, label in PHOTO_KINDS.items() if (app.photos or {}).get(kind)]
    return _templates.TemplateResponse(
        request,
        "application.html",
        {
            "app": app,
            "p": details_of(session, app),
            "submitted": format_kampala(app.submitted_at),
            "decided": format_kampala(app.decided_at) if app.decided_at else None,
            "photos": photos,
            "k": k,
            "company": get_settings().company_name,
        },
        headers=NO_STORE,
    )


@router.get("/a/{app_id}/photo/{kind}")
def review_photo(app_id: int, kind: str, k: str = Query(default=""), session: Session = Depends(get_session)):
    app = _authorised(session, app_id, k)
    raw = (app.photos or {}).get(kind) if kind in PHOTO_KINDS else None
    if not raw or raw.startswith(("http:", "https:", "whatsapp-media:")):
        raise HTTPException(status_code=404, detail="Not found")
    folder = Path(get_settings().media_dir).resolve()
    path = Path(raw).resolve()
    if not path.is_relative_to(folder) or not path.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(path, media_type="image/jpeg", headers=NO_STORE)
