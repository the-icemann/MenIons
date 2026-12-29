"""The web dashboard at /admin: sign-in, approvals, merchants, riders, the live map, money,
receipts and WhatsApp conversations."""

from __future__ import annotations

import html
import logging
import os
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx
import segno
from fastapi import APIRouter, Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import billing, orders, parcels, plans, service_area, signups
from app import media as stored
from app import merchants as shops
from app import riders as rider_apps
from app.bots import admin as admin_bot
from app.bots import customer as customer_bot
from app.bots import effects
from app.bots import merchant as merchant_bot
from app.bots.common import STATUS_LABELS, box, local_phone, ugx
from app.clock import KAMPALA, utcnow
from app.config import get_settings
from app.dashboard import activity, alerts, auth, data, journey, notifications, totp
from app.db import get_session
from app.messaging import MEDIA_REF, deliver, discard_outbox, refetch_media, take_outbox
from app.models import (
    Actor,
    AdminSession,
    AdminUser,
    AppSetting,
    AreaCheck,
    BikeCheck,
    BikePhoto,
    Conversation,
    Media,
    Merchant,
    Order,
    OrderStatus,
    PlanRequest,
    Rider,
    RiderApplication,
    Signup,
    SignupStatus,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/admin")
templates = Jinja2Templates(directory=str(Path(__file__).parent.parent / "templates" / "admin"))
HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Robots-Tag": "noindex",
    "Referrer-Policy": "strict-origin",  # map tiles need our origin; paths never leave the site
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
}
KAPSO_PLATFORM = "https://api.kapso.ai/platform/v1"
KAPSO_EMBED_KEY = "kapso_inbox_embed_url"
KAPSO_EMBED_NUMBER_KEY = "kapso_inbox_embed_number"  # the WhatsApp number id it was made for


def _when(at: datetime | None, fmt: str = "%d %b %Y %H:%M") -> str:
    if plans.never_ends(at):
        return "no expiry"
    return at.astimezone(KAMPALA).strftime(fmt) if at else "-"


templates.env.filters.update(
    ugx=lambda v: ugx(int(v or 0)),
    when=_when,
    time=lambda at: _when(at, "%H:%M"),
    day=lambda at: _when(at, "%a %d %b"),
    phone=lambda p: local_phone(p) if p else "-",
)


def install(app: FastAPI) -> None:
    app.include_router(router)

    @app.exception_handler(auth.NeedsLogin)
    def _to_login(request: Request, exc: auth.NeedsLogin):
        return RedirectResponse(exc.to, status_code=303, headers=HEADERS)


def _render(request: Request, name: str, context: dict, status_code: int = 200) -> HTMLResponse:
    context.setdefault("company", get_settings().company_name)
    context.setdefault("todo_total", getattr(request.state, "todo_total", None))
    context.setdefault("sections", getattr(request.state, "sections", {}))
    context.setdefault("msg", request.query_params.get("msg", "")[:200])
    signed = context.get("signed")
    context.setdefault("owner", signed is not None and auth.is_owner(signed.admin.email))
    return templates.TemplateResponse(request, name, context, status_code=status_code, headers=HEADERS)


def _page(session: Session, request: Request) -> auth.Signed:
    signed = auth.require(session, request, utcnow())
    session.commit()  # keeps last_seen_at
    summary = notifications.summary(session)
    request.state.todo_total = summary.total  # the badge on every page
    request.state.sections = notifications.sections(session, summary)  # and next to each menu entry
    return signed


SUBJECT_PAGE = re.compile(r"^/admin/(riders|merchants|orders)/\d+$")


def _attention(session: Session, signed: auth.Signed, back: str, **about) -> dict:
    """What a profile page shows first: its open alerts, each with a Handled button that comes
    back to this page."""
    return {"attention": alerts.cards(notifications.open_about(session, **about)), "back": back,
            "csrf": signed.session.csrf_token}  # fmt: skip


def _row_alerts(session: Session, subject: str, ids: list[int]) -> dict[int, tuple[int, alerts.Card]]:
    """For a list: each row's count of open alerts and the most serious one."""
    found = notifications.open_by(session, subject, ids)
    return {key: (len(rows), alerts.worst(rows)) for key, rows in found.items() if rows}


def _form_guard(session: Session, request: Request, csrf: str) -> auth.Signed:
    signed = auth.require(session, request, utcnow())
    if not auth.check_csrf(signed, csrf):
        raise HTTPException(status_code=403, detail="This form expired. Go back, reload the page and try again.")
    return signed


def _approver_guard(session: Session, request: Request, csrf: str) -> auth.Signed:
    """Approving a shop or a rider: every admin may, owners included."""
    return _form_guard(session, request, csrf)


def _owner_guard(session: Session, request: Request, csrf: str, action: str) -> auth.Signed:
    """Everything else that changes something (turning down, refunds, payments, the Kapso inbox):
    owners only. An admin trying one is recorded and reported."""
    signed = _form_guard(session, request, csrf)
    if not auth.is_owner(signed.admin.email):
        now = utcnow()
        discard_outbox(session)
        activity.record(session, request, "not_permitted", signed.admin.email, now, action=action)
        _commit_and_send(session, now)
        raise HTTPException(status_code=403, detail="Only an owner can do this. Ask one of the owners.")
    return signed


def _back(to: str, msg: str) -> RedirectResponse:
    """Back to a dashboard page. Only ever one of ours: never another site, nor //host.
    Callers build `to` from rows loaded from the database (merchant.id, app.id), never from
    the URL they were called with."""
    if not to.startswith("/admin") or to.startswith("//") or "\\" in to:
        to = "/admin"
    return RedirectResponse(f"{to}?msg={quote(msg)}", status_code=303, headers=HEADERS)


def _commit_and_send(session: Session, now: datetime) -> None:
    session.commit()
    deliver(session, take_outbox(session), now)


def _placeholder(line1: str, line2: str) -> Response:
    """A grey tile that says why there's no photo, where the photo would be."""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="320" height="240" viewBox="0 0 320 240">'
        '<rect width="320" height="240" rx="12" fill="#eceee9"/>'
        '<text x="160" y="112" text-anchor="middle" font-family="sans-serif" font-size="15" fill="#555">'
        f"{html.escape(line1)}</text>"
        '<text x="160" y="138" text-anchor="middle" font-family="sans-serif" font-size="12" fill="#777">'
        f"{html.escape(line2)}</text></svg>"
    )
    return Response(svg, media_type="image/svg+xml", headers=HEADERS)


def _photo(raw: str | None) -> Response:
    if raw and raw.startswith(MEDIA_REF):
        return _placeholder("Photo not downloaded from WhatsApp", "We'll try again each time this page opens")
    if not raw or raw.startswith(("http:", "https:")):
        raise HTTPException(status_code=404, detail="Not found")
    # Only files inside the media folder, whatever the stored path says (.., symlinks).
    folder = os.path.realpath(get_settings().media_dir)
    path = os.path.realpath(raw)
    if not path.startswith(folder + os.sep):
        raise HTTPException(status_code=404, detail="Not found")
    if not os.path.isfile(path):
        # Saved once, gone now: the disk it was on was replaced (a deploy without a volume).
        return _placeholder("Photo file missing", "Lost from the server's disk: check the Railway volume")
    kind = stored.file_type(path)
    if kind is None:
        return _placeholder("The saved file isn't a photo", "WhatsApp no longer has the original")
    return FileResponse(path, media_type=kind, headers=HEADERS)


def _cookie(response: Response, name: str, value: str, max_age: int, path: str = "/admin") -> None:
    response.set_cookie(
        name, value, max_age=max_age, path=path, httponly=True, secure=auth.secure_cookies(), samesite="lax"
    )


# --- Signing in --------------------------------------------------------------------------------


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request, session: Session = Depends(get_session)):
    signed = auth.current(session, request, utcnow())
    if signed is not None and signed.session.mfa_at is not None:
        return RedirectResponse("/admin", status_code=303, headers=HEADERS)
    s = get_settings()
    return _render(request, "login.html", {
        "google": auth.google_configured(),
        "dev": auth.dev_login_allowed(),
        "nobody": not s.admin_email_list,
        "error": request.query_params.get("error", ""),
    })  # fmt: skip


@router.get("/auth/google")
def google_start():
    if not auth.google_configured():
        return RedirectResponse("/admin/login?error=google", status_code=303, headers=HEADERS)
    state = secrets.token_urlsafe(24)
    response = RedirectResponse(auth.google_login_url(state), status_code=303, headers=HEADERS)
    _cookie(response, auth.STATE_COOKIE, state, 600, path="/admin/auth")
    return response


def _signed_in(session: Session, email: str) -> RedirectResponse:
    token = auth.start_session(session, email, utcnow())
    session.commit()
    response = RedirectResponse("/admin/2fa", status_code=303, headers=HEADERS)
    _cookie(response, auth.SESSION_COOKIE, token, auth.SESSION_HOURS * 3600)
    response.delete_cookie(auth.STATE_COOKIE, path="/admin/auth")
    return response


@router.get("/auth/callback")
def google_callback(
    request: Request, code: str = "", state: str = "", session: Session = Depends(get_session)
):
    expected = request.cookies.get(auth.STATE_COOKIE, "")
    if not code or not state or not expected or not secrets.compare_digest(state, expected):
        return RedirectResponse("/admin/login?error=state", status_code=303, headers=HEADERS)
    email = auth.google_email(code)
    if email is None:
        activity.record(session, request, "google_failed", None, utcnow())
        session.commit()
        return RedirectResponse("/admin/login?error=google", status_code=303, headers=HEADERS)
    if not auth.allowed(email):
        log.warning("dashboard sign-in refused for %s", email)
        activity.record(session, request, "refused", email, utcnow())
        _commit_and_send(session, utcnow())
        return RedirectResponse("/admin/login?error=denied", status_code=303, headers=HEADERS)
    return _signed_in(session, email)


@router.post("/auth/dev")
def dev_login(request: Request, email: str = Form(""), session: Session = Depends(get_session)):
    """On a laptop without Google set up: type an address from ADMIN_EMAILS. The
    authenticator code is still required. Never available outside ENV=development."""
    if not auth.dev_login_allowed() or not auth.allowed(email):
        if auth.dev_login_allowed() and email.strip():
            activity.record(session, request, "refused", email[:254], utcnow(), how="typed address")
            _commit_and_send(session, utcnow())
        return RedirectResponse("/admin/login?error=denied", status_code=303, headers=HEADERS)
    return _signed_in(session, email)


@router.get("/2fa", response_class=HTMLResponse)
def two_step_page(request: Request, session: Session = Depends(get_session)):
    signed = auth.current(session, request, utcnow())
    if signed is None:
        return RedirectResponse("/admin/login", status_code=303, headers=HEADERS)
    if signed.session.mfa_at is not None:
        return RedirectResponse("/admin", status_code=303, headers=HEADERS)
    admin = signed.admin
    setup = admin.totp_enabled_at is None
    qr = uri = None
    if setup:
        if not admin.totp_secret:
            admin.totp_secret = totp.new_secret()
        uri = totp.provisioning_uri(admin.totp_secret, admin.email, get_settings().company_name)
        qr = segno.make(uri, error="m").svg_inline(scale=5, border=2, dark="#111", light="#fff")
    session.commit()
    return _render(request, "twostep.html", {
        "setup": setup, "qr": qr, "secret": admin.totp_secret if setup else None, "email": admin.email,
        "csrf": signed.session.csrf_token, "error": request.query_params.get("error", ""),
    })  # fmt: skip


@router.post("/2fa")
def two_step_submit(
    request: Request, code: str = Form(""), csrf: str = Form(""), session: Session = Depends(get_session)
):
    now = utcnow()
    signed = auth.current(session, request, now)
    if signed is None or not auth.check_csrf(signed, csrf):
        return RedirectResponse("/admin/login", status_code=303, headers=HEADERS)
    admin = session.execute(
        select(AdminUser).where(AdminUser.id == signed.admin.id).with_for_update()
    ).scalar_one()
    step = totp.verify(admin.totp_secret or "", code, now.timestamp(), admin.totp_last_step)
    if step is None:
        row: AdminSession = signed.session
        row.failed_codes += 1
        if row.failed_codes >= auth.MAX_FAILED_CODES:
            activity.record(session, request, "locked_out", admin.email, now)
            session.delete(row)
            _commit_and_send(session, now)
            return RedirectResponse("/admin/login?error=codes", status_code=303, headers=HEADERS)
        activity.record(session, request, "wrong_code", admin.email, now, attempt=row.failed_codes)
        session.commit()
        return RedirectResponse("/admin/2fa?error=code", status_code=303, headers=HEADERS)
    admin.totp_last_step = step
    if admin.totp_enabled_at is None:
        activity.record(session, request, "two_step_set_up", admin.email, now)
    admin.totp_enabled_at = admin.totp_enabled_at or now
    activity.record(session, request, "signed_in", admin.email, now)
    admin.last_login_at = now
    signed.session.mfa_at = now
    signed.session.csrf_token = secrets.token_urlsafe(24)
    _commit_and_send(session, now)
    return RedirectResponse("/admin", status_code=303, headers=HEADERS)


@router.post("/logout")
def logout(request: Request, session: Session = Depends(get_session)):
    signed = auth.current(session, request, utcnow())
    if signed is not None and signed.session.mfa_at is not None:
        activity.record(session, request, "signed_out", signed.admin.email, utcnow())
    auth.sign_out(session, request)
    session.commit()
    response = RedirectResponse("/admin/login", status_code=303, headers=HEADERS)
    response.delete_cookie(auth.SESSION_COOKIE, path="/admin")
    return response


# --- Overview and approvals ------------------------------------------------------------------


@router.get("", response_class=HTMLResponse)
def overview(request: Request, session: Session = Depends(get_session)):
    signed = _page(session, request)
    now = utcnow()
    daily = data.daily_collected(session, now)
    o = data.overview(session, now)
    return _render(request, "overview.html", {
        "signed": signed, "nav": "overview", "o": o, "alerts": alerts.cards(o.alerts),
        "csrf": signed.session.csrf_token, "back": "overview",
        "arrivals": alerts.cards(o.arrivals),
        "periods": data.money_periods(session, now), "daily": daily,
        "daily_max": max([v for _, v in daily] + [1]),
    })  # fmt: skip


# --- Notifications: what needs tackling --------------------------------------------------------


@router.get("/notifications", response_class=HTMLResponse)
def notifications_page(request: Request, session: Session = Depends(get_session)):
    signed = _page(session, request)
    summary = notifications.summary(session)
    open_rows = notifications.open_alerts(session)
    return _render(request, "notifications.html", {
        "signed": signed, "nav": "notifications", "summary": summary, "alerts": alerts.cards(open_rows),
        "open_ids": ",".join(str(a.id) for a in open_rows),
        "handled": [(alerts.one(a), a) for a in notifications.handled(session)],
        "csrf": signed.session.csrf_token,
    })  # fmt: skip


@router.get("/notifications/count")
def notifications_count(request: Request, session: Session = Depends(get_session)):
    """For the badge, every 30 seconds. Doesn't count as using the dashboard: an idle session
    still ends after IDLE_HOURS."""
    signed = auth.current(session, request, utcnow(), touch=False)
    session.commit()
    if signed is None or signed.session.mfa_at is None:
        return JSONResponse({"signed_in": False}, status_code=401, headers=HEADERS)
    summary = notifications.summary(session)
    return JSONResponse(notifications.as_json(summary, notifications.sections(session, summary)), headers=HEADERS)


@router.post("/notifications/done")
def notifications_done(
    request: Request, ids: str = Form(""), back: str = Form(""), csrf: str = Form(""),
    session: Session = Depends(get_session),
):  # fmt: skip
    """Mark alerts handled. Owners and admins alike: it changes nothing but the list."""
    signed = _approver_guard(session, request, csrf)
    wanted = [int(x) for x in ids.split(",") if x.strip().isdigit()][:1000]
    now = utcnow()
    done = notifications.resolve(session, wanted, signed.admin.email, now)
    if done:
        activity.record(session, request, "alerts_handled", signed.admin.email, now, count=done)
    session.commit()
    msg = f"Marked {done} alert{'s' if done != 1 else ''} handled." if done else "Already handled."
    if SUBJECT_PAGE.match(back):  # a profile page: back to it
        return _back(back, msg)
    return _back("/admin" if back == "overview" else "/admin/notifications", msg)


@router.get("/approvals", response_class=HTMLResponse)
def approvals(request: Request, session: Session = Depends(get_session)):
    signed = _page(session, request)
    waiting, decided = data.applications(session)
    held = shops.awaiting_review(session)
    return _render(request, "approvals.html", {
        "signed": signed, "nav": "approvals", "shops": held, "applications": waiting, "decided": decided,
        "payments": data.payments_to_confirm(session), "area_reviews": data.area_reviews(session),
        "failed": data.failed_parcels(session), "step_labels": parcels.STEP_LABELS,
        "csrf": signed.session.csrf_token,
        "held_requests": {m.id: data.merchant_detail(session, m, utcnow()).held for m in held},
        "unchosen": shops.registered_not_chosen(session),
    })  # fmt: skip


# --- Merchants ---------------------------------------------------------------------------------


@router.get("/merchants", response_class=HTMLResponse)
def merchant_list(request: Request, status: str = "", session: Session = Depends(get_session)):
    signed = _page(session, request)
    rows = data.merchants(session, status or None)
    ids = [m.id for m in rows]
    return _render(request, "merchants.html", {
        "signed": signed, "nav": "merchants", "rows": rows, "status": status,
        "paid": data.merchant_paid_totals(session, ids), "flags": _row_alerts(session, "merchant", ids),
        "claimed": data.claimed_shop_ids(session), "unchosen": {m.id for m in shops.registered_not_chosen(session)},
        "counts": data.merchant_tab_counts(session), "now": utcnow(),
    })  # fmt: skip


def _merchant(session: Session, merchant_id: int) -> Merchant:
    merchant = session.get(Merchant, merchant_id)
    if merchant is None or merchant.phone.startswith("removed-"):
        raise HTTPException(status_code=404, detail="Not found")
    return merchant


@router.get("/merchants/{merchant_id}", response_class=HTMLResponse)
def merchant_page(request: Request, merchant_id: int, session: Session = Depends(get_session)):
    signed = _page(session, request)
    merchant = _merchant(session, merchant_id)
    now = utcnow()
    detail = data.merchant_detail(session, merchant, now)
    claimed = data.claimed_request(session, merchant)
    return _render(request, "merchant.html", {
        "signed": signed, "nav": "merchants", "d": detail, "m": merchant,
        "plan": plans.get_plan(merchant.plan) if merchant.plan else None,
        "plan_live": plans.plan_active(merchant, now),
        "by_hand": shops.paid_by_hand(session, merchant), "csrf": signed.session.csrf_token,
        "trial_review": shops.on_trial_review(merchant),
        "not_chosen": shops.is_not_chosen(merchant) and claimed is None,
        "can_trial": plans.can_take_trial(merchant) and not shops.payment_under_way(session, merchant),
        "trial_drops": plans.CATALOGUE[plans.TRIAL].drops, "trial_days": plans.TRIAL_DAYS,
        "claimed": claimed, "claimed_plan": plans.get_plan(claimed.plan) if claimed else None,
        "base": get_settings().public_base_url.rstrip("/"),
        "pickup_area": service_area.check(merchant.pickup_lat, merchant.pickup_lng)
        if merchant.pickup_lat is not None else None,
        "paid_total": data.merchant_paid_totals(session, [merchant.id]).get(merchant.id, 0),
        **_attention(session, signed, f"/admin/merchants/{merchant.id}", merchant_id=merchant.id),
    })  # fmt: skip


@router.get("/merchants/{merchant_id}/photos/{index}")
def merchant_photo(request: Request, merchant_id: int, index: int, session: Session = Depends(get_session)):
    _page(session, request)
    merchant = _merchant(session, merchant_id)
    photos = list(merchant.sample_photos or [])
    if not 0 <= index < len(photos):
        return _photo(None)
    name = f"shop-{merchant.id}-sample-{index}"
    found = refetch_media(photos[index], name)
    if stored.needs_repair(found):
        before = merchant.created_at + timedelta(minutes=1)
        found = stored.repair_in_order(session, merchant.phone, before, len(photos), index, name) or found
    if found != photos[index]:
        photos[index] = found
        merchant.sample_photos = photos
        session.commit()
    return _photo(found)


@router.get("/merchants/{merchant_id}/id-photo")
def merchant_id_photo(request: Request, merchant_id: int, session: Session = Depends(get_session)):
    _page(session, request)
    merchant = _merchant(session, merchant_id)
    if not merchant.id_photo:
        return _photo(None)
    found = refetch_media(merchant.id_photo, f"shop-{merchant.id}-id")
    if found != merchant.id_photo:
        merchant.id_photo = found
        session.commit()
    return _photo(found)


# --- Deliveries --------------------------------------------------------------------------------


def _order(session: Session, order_id: int) -> Order:
    order = session.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Not found")
    return order


def _stored_photo(session: Session, row: Media | BikePhoto, name: str, rider_id: int | None) -> Response:
    """Show a saved photo, downloading it first if that failed when it was sent, or again if
    what was saved isn't an image."""
    found = refetch_media(row.url, name)
    rider = session.get(Rider, rider_id) if rider_id else None
    if stored.needs_repair(found) and rider is not None and row.at is not None:
        found = stored.repair_near(session, rider.phone, row.at, name) or found
    if found != row.url:
        row.url = found
        session.commit()
    return _photo(found)


@router.get("/orders", response_class=HTMLResponse)
def order_list(
    request: Request,
    status: str = "",
    q: str = "",
    before: int | None = Query(default=None),
    shop: int | None = Query(default=None),
    rider: int | None = Query(default=None),
    session: Session = Depends(get_session),
):
    signed = _page(session, request)
    status = status if status == "open" or status in set(OrderStatus) else ""
    rows = data.orders_page(session, status, q.strip()[:40], before, merchant_id=shop, rider_id=rider)
    about = session.get(Merchant, shop) if shop else None
    who = session.get(Rider, rider) if rider else None
    return _render(request, "orders.html", {
        "signed": signed, "nav": "orders", "rows": rows, "status": status, "q": q.strip()[:40],
        "labels": STATUS_LABELS, "next": rows[-1].order.id if len(rows) == 100 else None,
        "flags": _row_alerts(session, "order", [r.order.id for r in rows]),
        "shop": about, "rider": who,
        "keep": (f"&shop={about.id}" if about else "") + (f"&rider={who.id}" if who else ""),
    })  # fmt: skip


@router.get("/orders/{order_id}", response_class=HTMLResponse)
def order_page(request: Request, order_id: int, session: Session = Depends(get_session)):
    signed = _page(session, request)
    order = _order(session, order_id)
    area = service_area.check(order.drop_lat, order.drop_lng) if order.drop_lat is not None else None
    failed = OrderStatus.FAILED
    return _render(request, "order.html", {
        "signed": signed, "nav": "orders", "o": order, "d": data.order_detail(session, order), "labels": STATUS_LABELS,
        "area": area, "area_name": service_area.AREA_NAME, "csrf": signed.session.csrf_token,
        "arrival": orders.arrival(session, order) if order.status in (OrderStatus.PICKED_UP, failed) else None,
        "radius": parcels.ARRIVAL_RADIUS_M, "step_labels": parcels.STEP_LABELS,
        "next_steps": parcels.NEXT_STEPS.get(order.parcel_return or "", ()) if order.status == failed else (),
        **_attention(session, signed, f"/admin/orders/{order.id}", order_id=order.id),
    })  # fmt: skip


@router.post("/orders/{order_id}/parcel/{action}")
def order_parcel_step(
    request: Request, order_id: int, action: str, csrf: str = Form(""), session: Session = Depends(get_session)
):
    """A failed parcel's way back: received at the office, sent out again, the shop collects it,
    we take it back, back with the shop. Owners and admins alike."""
    signed = _approver_guard(session, request, csrf)
    if action not in ("received", "redeliver", "shop_collects", "we_return", "back_with_shop"):
        raise HTTPException(status_code=404, detail="Not found")
    order = _order(session, order_id)
    back, now, email = f"/admin/orders/{order.id}", utcnow(), signed.admin.email
    discard_outbox(session)
    try:
        if action == "redeliver":
            steps = parcels.NEXT_STEPS.get(order.parcel_return or "", ())
            if order.status != OrderStatus.FAILED or "redeliver" not in steps:
                raise parcels.ParcelError("confirm the parcel is at the office first")
            held = order.drop_used
            side_effects = orders.transition(session, order, OrderStatus.READY, Actor.ADMIN, actor_id=email, at=now)
            effects.run(session, side_effects)
            used = "" if held else " It used one of the shop's drops (the last one was given back)."
            msg = f"{order.code} is back in the queue: riders collect it at the office.{used}"
        else:
            msg = parcels.office_step(session, order, action, email, now)
    except (parcels.ParcelError, orders.InvalidTransition, orders.TransitionConditionFailed) as exc:
        session.rollback()
        return _back(back, str(exc))
    activity.record(session, request, "parcel_step", email, now, order=order.code, step=action)
    _commit_and_send(session, now)
    return _back(back, msg)


@router.post("/orders/{order_id}/review/{decision}")
def order_failure_review(
    request: Request, order_id: int, decision: str, note: str = Form(""), csrf: str = Form(""),
    session: Session = Depends(get_session),
):  # fmt: skip
    """The office's review of a failed delivery: give the drop back, or keep it used (with a
    reason the shop is told). Owners and admins alike."""
    signed = _approver_guard(session, request, csrf)
    if decision not in ("give_back", "keep"):
        raise HTTPException(status_code=404, detail="Not found")
    order = _order(session, order_id)
    back, now, email = f"/admin/orders/{order.id}", utcnow(), signed.admin.email
    discard_outbox(session)
    try:
        msg = parcels.review_failure(session, order, email, decision == "give_back", note, now)
    except parcels.ParcelError as exc:
        session.rollback()
        return _back(back, str(exc))
    kind = "failure_drop_returned" if decision == "give_back" else "failure_drop_kept"
    activity.record(session, request, kind, email, now, order=order.code, note=note.strip()[:300] or None)
    _commit_and_send(session, now)
    return _back(back, msg)


@router.post("/orders/{order_id}/area/{action}")
def order_area_decide(
    request: Request, order_id: int, action: str, csrf: str = Form(""), session: Session = Depends(get_session)
):
    """A customer just outside the service area: deliver anyway (allow), or cancel and give the
    shop its drop back (refuse). Owners and admins alike."""
    signed = _approver_guard(session, request, csrf)
    if action not in ("allow", "refuse"):
        raise HTTPException(status_code=404, detail="Not found")
    order = _order(session, order_id)
    back = f"/admin/orders/{order.id}"
    if order.status != OrderStatus.BOOKED or order.area_check != AreaCheck.REVIEW:
        return _back(back, "Already decided.")
    merchant = session.get(Merchant, order.merchant_id)
    now = utcnow()
    email = signed.admin.email
    discard_outbox(session)
    try:
        if action == "allow":
            order.area_check = AreaCheck.ALLOWED
            side_effects = orders.transition(session, order, OrderStatus.READY, Actor.ADMIN, actor_id=email, at=now,
                                             data={"area": "allowed"})  # fmt: skip
            box(session).text(order.customer_phone, customer_bot.ready_text(
                order, merchant, thanks="✅ Good news: we can deliver to your location."))  # fmt: skip
            box(session).text(merchant.phone, merchant_bot.code_for_shop(order, "✅ Our office allowed the location"),
                              optional=True)  # fmt: skip
        else:
            order.area_check = AreaCheck.REFUSED
            side_effects = orders.transition(session, order, OrderStatus.CANCELLED, Actor.ADMIN, actor_id=email,
                                             at=now, data={"reason": "outside_service_area"})  # fmt: skip
    except (orders.InvalidTransition, orders.TransitionConditionFailed) as exc:
        session.rollback()
        return _back(back, str(exc))
    effects.run(session, side_effects)
    check = service_area.check(order.drop_lat, order.drop_lng)
    activity.record(session, request, "area_allowed" if action == "allow" else "area_refused", email, now,
                    order=order.code, shop=merchant.shop_name, outside=check.distance_text)  # fmt: skip
    _commit_and_send(session, now)
    if action == "allow":
        return _back(back, "Allowed: the customer has their code and riders are being offered the job.")
    return _back(back, "Refused: cancelled, the shop got its drop back, and both were told.")


@router.get("/orders/{order_id}/photos/{media_id}")
def order_photo(request: Request, order_id: int, media_id: int, session: Session = Depends(get_session)):
    _page(session, request)
    order, media = _order(session, order_id), session.get(Media, media_id)
    if media is None or media.order_id != order.id:
        return _photo(None)
    return _stored_photo(session, media, f"{order.code}-{media.kind}-{media.id}", media.rider_id)


@router.get("/bike-photos/{photo_id}")
def bike_photo(request: Request, photo_id: int, session: Session = Depends(get_session)):
    _page(session, request)
    photo = session.get(BikePhoto, photo_id)
    if photo is None:
        return _photo(None)
    check = session.get(BikeCheck, photo.bike_check_id)
    return _stored_photo(session, photo, f"bike-photo-{photo.id}", check.rider_id if check else None)


@router.post("/merchants/{merchant_id}/approve")
def merchant_approve(
    request: Request, merchant_id: int, csrf: str = Form(""), session: Session = Depends(get_session)
):
    signed = _approver_guard(session, request, csrf)
    now = utcnow()
    merchant = _merchant(session, merchant_id)
    discard_outbox(session)
    try:
        start = shops.approve(session, merchant, signed.admin.email, now)
    except shops.ReviewError as exc:
        session.rollback()
        return _back(f"/admin/merchants/{merchant.id}", str(exc))
    activity.record(session, request, "shop_approved", signed.admin.email, now,
                    shop=merchant.shop_name, merchant_id=merchant.id, plan=start.plan.name)  # fmt: skip
    _commit_and_send(session, now)
    return _back(f"/admin/merchants/{merchant.id}", f"Approved: {start.plan.name} started.")


@router.post("/merchants/{merchant_id}/approve-trial")
def merchant_approve_trial(
    request: Request, merchant_id: int, csrf: str = Form(""), session: Session = Depends(get_session)
):
    """A shop that registered but never chose: the office starts its free trial."""
    signed = _approver_guard(session, request, csrf)
    now = utcnow()
    merchant = _merchant(session, merchant_id)
    discard_outbox(session)
    try:
        start = shops.approve_on_trial(session, merchant, signed.admin.email, now)
    except shops.ReviewError as exc:
        session.rollback()
        return _back(f"/admin/merchants/{merchant.id}", str(exc))
    activity.record(session, request, "shop_approved", signed.admin.email, now,
                    shop=merchant.shop_name, merchant_id=merchant.id, plan=start.plan.name)  # fmt: skip
    _commit_and_send(session, now)
    return _back(f"/admin/merchants/{merchant.id}", f"Approved: {start.plan.name} started.")


@router.post("/merchants/{merchant_id}/reject")
def merchant_reject(
    request: Request,
    merchant_id: int,
    reason: str = Form(""),
    returned_by_hand: str = Form(""),
    csrf: str = Form(""),
    session: Session = Depends(get_session),
):
    signed = _owner_guard(session, request, csrf, "turn down a shop and refund it")
    now = utcnow()
    merchant = _merchant(session, merchant_id)
    if shops.paid_by_hand(session, merchant) and returned_by_hand != "yes":
        return _back(
            f"/admin/merchants/{merchant.id}", "They paid by hand: send the money back first, then tick the box."
        )
    discard_outbox(session)
    try:
        refund = shops.reject(session, merchant, signed.admin.email, reason, now)
    except shops.ReviewError as exc:
        session.rollback()
        return _back(f"/admin/merchants/{merchant.id}", str(exc))
    activity.record(session, request, "shop_turned_down", signed.admin.email, now,
                    shop=merchant.shop_name, merchant_id=merchant.id, reason=merchant.review_note)  # fmt: skip
    _commit_and_send(session, now)
    if refund is None:
        return _back(f"/admin/merchants/{merchant.id}", "Turned down. Nothing was paid: nothing to refund.")
    how = "recorded as sent back by hand" if refund.method == "manual" else "sent to pawaPay"
    return _back(f"/admin/merchants/{merchant.id}", f"Turned down. Refund {how}.")


# --- Hand payments: the dashboard's twin of /approve and /reject ---------------------------------


def _claimed(session: Session, request_id: int) -> tuple[PlanRequest, Merchant]:
    request = session.get(PlanRequest, request_id)
    if request is None:
        raise HTTPException(status_code=404, detail="Not found")
    return request, _merchant(session, request.merchant_id)


@router.post("/payments/{request_id}/confirm")
def payment_confirm(
    request: Request,
    request_id: int,
    approve_shop: str = Form(""),
    csrf: str = Form(""),
    session: Session = Depends(get_session),
):
    """The money is in the Mobile Money account: the plan starts (a renewal queues). A new shop
    can be approved in the same step (approve_shop=yes), or left for review."""
    signed = _owner_guard(session, request, csrf, "confirm a payment")
    plan_request, merchant = _claimed(session, request_id)
    back = f"/admin/merchants/{merchant.id}"
    now = utcnow()
    email = signed.admin.email
    discard_outbox(session)
    try:
        approval = plans.approve_plan_request(session, plan_request, email, now)
        if approval is None:
            session.rollback()
            return _back(back, f"{plan_request.momo_reference} was already confirmed.")
        if approval.held and approve_shop == "yes":
            start = shops.approve(session, merchant, email, now)
            if approval.receipt is None:
                billing.ask_admins_for_fdn(session, approval.fiscal)
            msg = f"Payment confirmed and shop approved: {start.plan.name} started."
        else:
            admin_bot.announce_payment_approval(session, approval, now, review_link=False)
            msg = ("Payment confirmed. Review the shop below to start its plan." if approval.held
                   else f"Payment confirmed: {plans.get_plan(plan_request.plan).name} "
                        + ("queued after the current plan." if approval.start.queued else "started."))  # fmt: skip
    except (plans.PlanError, shops.ReviewError) as exc:
        session.rollback()
        return _back(back, str(exc))
    both = approve_shop == "yes" and approval.held
    activity.record(session, request, "payment_confirmed", email, now, shop=merchant.shop_name,
                    merchant_id=merchant.id, reference=plan_request.momo_reference,
                    amount=plan_request.amount_ugx, shop_approved="yes" if both else None)  # fmt: skip
    _commit_and_send(session, now)
    return _back(back, msg)


@router.post("/payments/{request_id}/reject")
def payment_reject(request: Request, request_id: int, csrf: str = Form(""), session: Session = Depends(get_session)):
    """The money never arrived: the merchant is told to check and try again."""
    signed = _owner_guard(session, request, csrf, "mark a payment as not received")
    plan_request, merchant = _claimed(session, request_id)
    back = f"/admin/merchants/{merchant.id}"
    now = utcnow()
    discard_outbox(session)
    try:
        plans.reject_plan_request(session, plan_request, signed.admin.email, now)
    except plans.PlanError as exc:
        session.rollback()
        return _back(back, str(exc))
    admin_bot.tell_payment_not_found(session, plan_request)
    activity.record(session, request, "payment_not_received", signed.admin.email, now, shop=merchant.shop_name,
                    merchant_id=merchant.id, reference=plan_request.momo_reference)  # fmt: skip
    _commit_and_send(session, now)
    return _back(back, f"Marked as not received; {merchant.shop_name} was told.")


# --- Riders and the map ------------------------------------------------------------------------


@router.get("/riders", response_class=HTMLResponse)
def rider_list(request: Request, session: Session = Depends(get_session)):
    signed = _page(session, request)
    rows = data.riders(session)
    ids = [r.id for r in rows]
    return _render(request, "riders.html", {
        "signed": signed, "nav": "riders", "rows": rows,
        "delivered": data.delivered_counts(session, ids), "last": data.last_check_ins(session, ids),
        "flags": _row_alerts(session, "rider", ids), "busy": data.jobs_in_hand(session, ids),
        "bikes": data.bike_codes(session),
        "applications": len(data.applications(session)[0]),
    })  # fmt: skip


@router.get("/riders/{rider_id}", response_class=HTMLResponse)
def rider_page(request: Request, rider_id: int, session: Session = Depends(get_session)):
    signed = _page(session, request)
    rider = session.get(Rider, rider_id)
    if rider is None or rider.phone.startswith("removed-"):
        raise HTTPException(status_code=404, detail="Not found")
    d = data.rider_detail(session, rider)
    points = [
        {"lat": c.lat, "lng": c.lng, "at": _when(c.done_at), "accuracy": c.accuracy_m}
        for c in d.check_ins if c.lat is not None
    ]  # fmt: skip
    application = data.rider_application(session, rider)
    return _render(request, "rider.html", {
        "signed": signed, "nav": "riders", "d": d, "r": rider, "points": points,
        "bike_checks": data.bike_checks(session, rider),
        "exact_days": get_settings().checkin_exact_days,
        "application": application,
        "documents": [(kind, label) for kind, label in rider_apps.PHOTO_KINDS.items()
                      if application is not None and (application.photos or {}).get(kind)],
        **_attention(session, signed, f"/admin/riders/{rider.id}", rider_id=rider.id),
    })  # fmt: skip


@router.get("/map", response_class=HTMLResponse)
def live_map(request: Request, session: Session = Depends(get_session)):
    signed = _page(session, request)
    return _render(request, "map.html", {"signed": signed, "nav": "map"})


@router.get("/map.json")
def live_map_data(request: Request, session: Session = Depends(get_session)):
    _page(session, request)
    return JSONResponse(
        {"riders": data.live_riders(session, utcnow()), "shops": data.shop_pins(session)}, headers=HEADERS
    )


# --- Website sign-ups ------------------------------------------------------------------------


@router.get("/signups", response_class=HTMLResponse)
def signups_page(request: Request, session: Session = Depends(get_session)):
    signed = _page(session, request)
    rows = list(session.execute(select(Signup).order_by(Signup.id.desc()).limit(300)).scalars())
    waiting = [s for s in rows if s.status in signups.OPEN]
    done = [s for s in rows if s.status not in signups.OPEN][:50]
    return _render(request, "signups.html", {
        "signed": signed, "nav": "signups", "waiting": waiting[::-1], "done": done, "csrf": signed.session.csrf_token,
        "link": signups.send_link, "sandbox": get_settings().whatsapp_sandbox,
        "kapso_url": get_settings().kapso_sandbox_url or "https://app.kapso.ai",
        "stages": {s.id: journey.journey(session, s) for s in done},
    })  # fmt: skip


def _signup(session: Session, signup_id: int) -> Signup:
    signup = session.get(Signup, signup_id)
    if signup is None:
        raise HTTPException(status_code=404, detail="Not found")
    return signup


@router.get("/signups/{signup_id}", response_class=HTMLResponse)
def signup_page(request: Request, signup_id: int, session: Session = Depends(get_session)):
    """One sign-up: what they told the website, and how far they have got since."""
    signed = _page(session, request)
    signup = _signup(session, signup_id)
    return _render(request, "signup.html", {
        "signed": signed, "nav": "signups", "s": signup, "j": journey.journey(session, signup),
        "csrf": signed.session.csrf_token, "link": signups.send_link, "open": signup.status in signups.OPEN,
    })  # fmt: skip


@router.post("/signups/{signup_id}/{action}")
def signup_action(
    request: Request, signup_id: int, action: str, csrf: str = Form(""), code: str = Form(""),
    session: Session = Depends(get_session),
):  # fmt: skip
    signed = _approver_guard(session, request, csrf)
    if action not in ("code", "activated", "dismiss"):
        raise HTTPException(status_code=404, detail="Not found")
    signup, now = _signup(session, signup_id), utcnow()
    if signup.status not in signups.OPEN:
        return _back("/admin/signups", "Already done.")
    signup.handled_by, signup.handled_at = signed.admin.email, now
    if action == "code":
        text = signups.activation_text(code)
        if not text:
            return _back(
                "/admin/signups",
                "Paste Kapso's Open WhatsApp link for the sandbox number (or its 6-character code).",
            )
        signup.code, signup.status = text, SignupStatus.CODE_SENT
        msg = f"Code saved for {signup.name}: tap Send them the code."
    elif action == "activated":
        signup.status, signup.activated_at = SignupStatus.ACTIVATED, now
        msg = f"{signup.name} marked activated."
    else:
        signup.status = SignupStatus.DISMISSED
        msg = f"{signup.name}'s sign-up dismissed."
    activity.record(session, request, f"signup_{action}", signed.admin.email, now, signup=signup.name)
    session.commit()
    return _back("/admin/signups", msg)


# --- Rider applications ------------------------------------------------------------------------


def _application(session: Session, app_id: int) -> RiderApplication:
    app = session.get(RiderApplication, app_id)
    if app is None:
        raise HTTPException(status_code=404, detail="Not found")
    return app


@router.get("/applications/{app_id}", response_class=HTMLResponse)
def application_page(request: Request, app_id: int, session: Session = Depends(get_session)):
    signed = _page(session, request)
    app = _application(session, app_id)
    photos = [(kind, label) for kind, label in rider_apps.PHOTO_KINDS.items() if (app.photos or {}).get(kind)]
    return _render(request, "application.html", {
        "signed": signed, "nav": "approvals", "a": app, "p": rider_apps.details_of(session, app), "photos": photos,
        "csrf": signed.session.csrf_token,
    })  # fmt: skip


@router.get("/applications/{app_id}/photos/{kind}")
def application_photo(request: Request, app_id: int, kind: str, session: Session = Depends(get_session)):
    _page(session, request)
    app = _application(session, app_id)
    raw = (app.photos or {}).get(kind) if kind in rider_apps.PHOTO_KINDS else None
    if raw:
        name = f"apply-{app.id}-{kind}"
        found = refetch_media(raw, name)
        if stored.needs_repair(found):
            kinds = list(rider_apps.PHOTO_KINDS)
            before = app.submitted_at + timedelta(minutes=1)
            found = stored.repair_in_order(session, app.phone, before, len(kinds), kinds.index(kind), name) or found
        if found != raw:
            app.photos = {**app.photos, kind: found}
            session.commit()
            raw = found
    return _photo(raw)


@router.post("/applications/{app_id}/{action}")
def application_decide(
    request: Request,
    app_id: int,
    action: str,
    reason: str = Form(""),
    csrf: str = Form(""),
    session: Session = Depends(get_session),
):
    if action not in ("approve", "reject"):
        raise HTTPException(status_code=404, detail="Not found")
    if action == "approve":
        signed = _approver_guard(session, request, csrf)
    else:
        signed = _owner_guard(session, request, csrf, "turn down a rider")
    now = utcnow()
    app = _application(session, app_id)
    discard_outbox(session)
    try:
        if action == "approve":
            rider = rider_apps.approve(session, app, signed.admin.email, now)
        else:
            reason = " ".join(reason.split())
            if not reason:
                return _back(f"/admin/applications/{app.id}", "Give a reason: the applicant is told it.")
            rider_apps.reject(session, app, signed.admin.email, reason, now)
            rider = None
    except rider_apps.ApplicationError as exc:
        session.rollback()
        return _back(f"/admin/applications/{app.id}", str(exc))
    activity.record(session, request, "rider_approved" if rider is not None else "rider_turned_down",
                    signed.admin.email, now, applicant=app.name, application_id=app.id,
                    reason=None if rider is not None else reason)  # fmt: skip
    rider_apps.tell_applicant(session, app, rider)
    _commit_and_send(session, now)
    if rider is not None:
        return _back(
            f"/admin/riders/{rider.id}", f"{rider.name} approved. Put them on the roster from WhatsApp: /roster"
        )
    return _back(f"/admin/applications/{app.id}", "Turned down; they were told why.")


# --- Money, receipts, conversations ------------------------------------------------------------


@router.get("/payments", response_class=HTMLResponse)
def payments_page(request: Request, session: Session = Depends(get_session)):
    signed = _page(session, request)
    now = utcnow()
    return _render(request, "payments.html", {
        "signed": signed, "nav": "payments", "periods": data.money_periods(session, now),
        "requests": data.recent_requests(session), "deposits": data.recent_deposits(session),
        "refunds": data.recent_refunds(session),
    })  # fmt: skip


@router.get("/receipts", response_class=HTMLResponse)
def receipts_list(request: Request, before: int | None = Query(default=None), session: Session = Depends(get_session)):
    signed = _page(session, request)
    rows = data.receipts_page(session, before)
    return _render(request, "receipts.html", {
        "signed": signed, "nav": "receipts", "rows": rows,
        "next": rows[-1].id if len(rows) == 100 else None,
    })  # fmt: skip


def _kapso_embed(session: Session) -> str | None:
    row = session.get(AppSetting, KAPSO_EMBED_KEY)
    return row.value if row else None


def _embed_number(session: Session) -> str | None:
    row = session.get(AppSetting, KAPSO_EMBED_NUMBER_KEY)
    return row.value if row else None


def _set(session: Session, key: str, value: str) -> None:
    row = session.get(AppSetting, key) or AppSetting(key=key, value=value)
    row.value, row.updated_at = value, utcnow()
    session.add(row)


@router.get("/conversations", response_class=HTMLResponse)
def conversations(request: Request, session: Session = Depends(get_session)):
    signed = _page(session, request)
    s = get_settings()
    owner = auth.is_owner(signed.admin.email)
    embed = _kapso_embed(session)
    return _render(request, "conversations.html", {
        "signed": signed, "nav": "conversations", "rows": data.conversations(session),
        "label": data.step_label, "csrf": signed.session.csrf_token,
        # Kapso's inbox can send messages, and its address is the key to it: owners only.
        "embed": embed if owner else None, "inbox_connected": embed is not None,
        "embed_stale": embed is not None and _embed_number(session) != s.whatsapp_phone_number_id,
        "can_read": kapso_readable(),
        "can_connect": s.whatsapp_provider == "kapso" and bool(s.kapso_api_key and s.whatsapp_phone_number_id),
        "display_number": f"+{s.whatsapp_display_number}" if s.whatsapp_display_number else None,
    })  # fmt: skip


def kapso_readable() -> bool:
    s = get_settings()
    return s.whatsapp_provider == "kapso" and bool(s.kapso_api_key and s.whatsapp_phone_number_id)


@dataclass
class ChatMessage:
    at: datetime | None
    inbound: bool
    text: str
    status: str = ""


def _kapso_time(m: dict) -> datetime | None:
    raw = m.get("timestamp") or m.get("created_at") or (m.get("kapso") or {}).get("created_at")
    try:
        if isinstance(raw, int | float) or (isinstance(raw, str) and raw.isdigit()):
            return datetime.fromtimestamp(int(raw), tz=UTC)
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")) if raw else None
    except ValueError:
        return None


def _kapso_text(m: dict) -> str:
    """The words of a message, or what it was ([photo], a tapped button…)."""
    kapso = m.get("kapso") or {}
    kind = m.get("type") or m.get("message_type") or ""
    text = (
        (m.get("text") or {}).get("body") if isinstance(m.get("text"), dict) else m.get("text")
    ) or kapso.get("content") or m.get("content")
    if not text and kind == "interactive":
        reply = (m.get("interactive") or {})
        reply = reply.get("button_reply") or reply.get("list_reply") or {}
        text = reply.get("title") and f"tapped: {reply['title']}"
    if not text and kind == "button":
        text = (m.get("button") or {}).get("text") and f"tapped: {m['button']['text']}"
    if not text and kind == "template":
        text = f"[template {(m.get('template') or {}).get('name', '')}]".replace(" ]", "]")
    if not text and kind in ("image", "video", "audio", "document", "sticker", "location"):
        caption = (m.get(kind) or {}).get("caption")
        text = f"[{ {'image': 'photo'}.get(kind, kind)}]" + (f" {caption}" if caption else "")
    return str(text or f"[{kind or 'message'}]")


def kapso_messages(phone: str) -> list[ChatMessage]:
    """The last 100 messages with one phone, oldest first, read from Kapso (we don't keep them).
    TODO(kapso-docs): the message shape; Meta-style ({type, text: {body}, timestamp}) with a
    'kapso' block ({direction, status, content}) and a flat shape are both read."""
    s = get_settings()
    response = httpx.get(
        f"{KAPSO_PLATFORM}/whatsapp/messages",
        headers={"X-API-Key": s.kapso_api_key},
        params={"phone_number_id": s.whatsapp_phone_number_id, "phone_number": phone.lstrip("+"), "limit": 100},
        timeout=15,
    )
    response.raise_for_status()
    body = response.json()
    items = body.get("data", body) if isinstance(body, dict) else body
    out = []
    for m in items if isinstance(items, list) else []:
        kapso = m.get("kapso") or {}
        direction = m.get("direction") or kapso.get("direction") or ""
        out.append(ChatMessage(
            at=_kapso_time(m), inbound=direction == "inbound", text=_kapso_text(m),
            status=str(m.get("status") or kapso.get("status") or ""),
        ))  # fmt: skip
    out.sort(key=lambda c: c.at or datetime.min.replace(tzinfo=UTC))
    return out


@router.get("/conversations/{phone}", response_class=HTMLResponse)
def chat_page(request: Request, phone: str, session: Session = Depends(get_session)):
    """One person's WhatsApp messages, read-only, for everyone signed in. Who read whose chat
    goes in the activity trace."""
    signed = _page(session, request)
    conversation = session.get(Conversation, phone)
    if conversation is None:
        raise HTTPException(status_code=404, detail="Not found")
    name = data.name_for(session, phone)
    messages, error = [], ""
    if not kapso_readable():
        error = "Reading chats needs WHATSAPP_PROVIDER=kapso with KAPSO_API_KEY and WHATSAPP_PHONE_NUMBER_ID."
    else:
        try:
            messages = kapso_messages(phone)
        except (httpx.HTTPError, ValueError, AttributeError):
            log.exception("Kapso messages")
            error = "Kapso didn't answer. Try again in a minute."
    now = utcnow()
    activity.record(session, request, "chat_read", signed.admin.email, now, phone=phone, name=name)
    session.commit()
    return _render(request, "chat.html", {
        "signed": signed, "nav": "conversations", "c": conversation, "name": name,
        "messages": messages, "error": error,
    })  # fmt: skip


def create_kapso_embed() -> str:
    """Ask Kapso for an inbox scoped to our WhatsApp number that may be shown on our site.
    TODO(kapso-docs): the response shape; both {"data": {...}} and a bare object are accepted."""
    s = get_settings()
    origin = "{0.scheme}://{0.netloc}".format(urlparse(s.public_base_url))
    response = httpx.post(
        f"{KAPSO_PLATFORM}/inbox_embeds",
        headers={"X-API-Key": s.kapso_api_key},
        json={"inbox_embed": {
            "name": f"{s.company_name} dashboard", "scope_type": "phone_number",
            "scope_id": s.whatsapp_phone_number_id, "allowed_origins": [origin], "language": "en",
        }},  # fmt: skip
        timeout=15,
    )
    response.raise_for_status()
    body = response.json()
    url = (body.get("data") or body).get("embed_url")
    if not url:
        raise ValueError("Kapso did not return an embed_url")
    return url


@router.post("/conversations/kapso")
def connect_kapso(
    request: Request, csrf: str = Form(""), embed_url: str = Form(""), session: Session = Depends(get_session)
):
    signed = _owner_guard(session, request, csrf, "connect the Kapso inbox")
    url = embed_url.strip()
    if url:
        if not url.startswith("https://"):
            return _back("/admin/conversations", "The inbox address must start with https://")
    else:
        try:
            url = create_kapso_embed()
        except (httpx.HTTPError, ValueError) as exc:
            log.exception("Kapso inbox embed")
            return _back("/admin/conversations", f"Kapso refused: {exc}"[:200])
    _set(session, KAPSO_EMBED_KEY, url)
    # A pasted address may be for any number; one we create is for the bot's current number.
    _set(session, KAPSO_EMBED_NUMBER_KEY, "" if embed_url.strip() else get_settings().whatsapp_phone_number_id)
    activity.record(session, request, "kapso_connected", signed.admin.email, utcnow())
    session.commit()
    return _back("/admin/conversations", "Kapso inbox connected.")


@router.post("/conversations/kapso/remove")
def disconnect_kapso(request: Request, csrf: str = Form(""), session: Session = Depends(get_session)):
    signed = _owner_guard(session, request, csrf, "remove the Kapso inbox")
    row = session.get(AppSetting, KAPSO_EMBED_KEY)
    if row is not None:
        session.delete(row)
        activity.record(session, request, "kapso_removed", signed.admin.email, utcnow())
    if (number := session.get(AppSetting, KAPSO_EMBED_NUMBER_KEY)) is not None:
        session.delete(number)
    session.commit()
    return _back("/admin/conversations", "Kapso inbox removed from the dashboard.")



# --- Activity ----------------------------------------------------------------------------------


@router.get("/activity", response_class=HTMLResponse)
def activity_page(request: Request, group: str = "", email: str = "", session: Session = Depends(get_session)):
    signed = _page(session, request)
    group = group if group in {g for g, _ in activity.GROUPS} else ""
    return _render(request, "activity.html", {
        "signed": signed, "nav": "activity", "rows": activity.timeline(session, group, email),
        "group": group, "groups": activity.GROUPS, "email": email.strip().lower(),
        "admins": activity.admins_seen(session), "keep_days": activity.ADMIN_EVENT_DAYS,
    })  # fmt: skip
