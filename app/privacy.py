"""Personal data: the public privacy notice, the scheduled clean-up, and requests to see or
delete what we hold about a phone number (Data Protection and Privacy Act, 2019).

Receipts and payment records are never deleted: they are financial records, sealed by the
receipts hash chain, and tax law requires them.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import Numeric, String, cast, delete, func, or_, select, update
from sqlalchemy.orm import Session

from app.clock import utcnow
from app.config import get_settings
from app.dashboard.activity import ADMIN_EVENT_DAYS
from app.models import (
    AdminAlert,
    AdminEvent,
    ApplicationStatus,
    CheckIn,
    Conversation,
    Deposit,
    Media,
    Merchant,
    MerchantStatus,
    Order,
    OrderStatus,
    Receipt,
    Rider,
    RiderApplication,
    Shift,
    Signup,
    WebhookEvent,
)

log = logging.getLogger(__name__)
PRIVACY_UPDATED = "29 December 2026"
# FAILED counts as finished here: it only moves on if an admin reschedules it, which may never happen.
CLOSED = (OrderStatus.DELIVERED, OrderStatus.CANCELLED, OrderStatus.FAILED)
OPEN = tuple(s for s in OrderStatus if s not in CLOSED)
PURGED = {"purged": True}
REMOVED = "(removed)"


def privacy_link() -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/privacy"


def terms_link() -> str:
    return get_settings().terms_url


def checkin_when() -> str:
    """When a rider on shift is sent a check-in link, in words: "when a shift starts and about
    every 2 hours during it", or only at the start when SHIFT_LOCATION_MINUTES=0 turns the
    during-shift links off."""
    minutes = get_settings().shift_location_minutes
    if minutes <= 0:
        return "when a shift starts"
    every = f"{minutes} minutes" if minutes % 60 else ("hour" if minutes == 60 else f"{minutes // 60} hours")
    return f"when a shift starts and about every {every} during it"


# --- The notice --------------------------------------------------------------------------

router = APIRouter()
_templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))


@router.get("/privacy", response_class=HTMLResponse)
def privacy_notice(request: Request):
    from app.merchants import MAX_SAMPLE_PHOTOS  # here: app.merchants imports the bots, which import this

    settings = get_settings()
    return _templates.TemplateResponse(
        request,
        "privacy.html",
        {
            "company": {
                "name": settings.company_name,
                "address": settings.company_address,
                "tin": settings.company_tin,
            },
            "contact": settings.privacy_contact or settings.company_phone,
            "retention_days": settings.data_retention_days,
            "checkin_exact_days": settings.checkin_exact_days,
            "checkin_when": checkin_when(),
            "max_sample_photos": MAX_SAMPLE_PHOTOS,
            "terms_url": settings.terms_url,
            "updated": PRIVACY_UPDATED,
        },
    )


# --- Clean-up -----------------------------------------------------------------------------


def _delete_files(rows: list[Media]) -> int:
    folder = Path(get_settings().media_dir).resolve()
    removed = 0
    for media in rows:
        path = Path(media.url)
        if media.url.startswith(("http:", "https:", "whatsapp-media:")):
            continue
        try:
            resolved = path.resolve()
            if resolved.is_relative_to(folder) and resolved.is_file():
                resolved.unlink()
                removed += 1
        except OSError:
            log.warning("could not delete %s", media.url)
    return removed


def _delete_paths(paths: list[str]) -> None:
    _delete_files([Media(url=p) for p in paths if p])


def discard_context_files(conversation: Conversation) -> int:
    """Delete photos a conversation saved but never attached to anything: an application or a
    bike handover left unfinished. Their paths live only in the conversation's context."""
    photos = (conversation.context or {}).get("photos") or []
    paths = list(photos.values()) if isinstance(photos, dict) else list(photos)
    paths.append((conversation.context or {}).get("id_photo"))  # a shop's ID, registration not finished
    paths = [p for p in paths if isinstance(p, str)]
    _delete_paths(paths)
    return len(paths)


def _forget_shop_id(merchant: Merchant) -> None:
    _delete_paths([merchant.id_photo] if merchant.id_photo else [])
    merchant.id_role = merchant.id_name = merchant.id_type = merchant.id_number = merchant.id_photo = None
    merchant.id_given_at = None


def _purge_application(app: RiderApplication, now: datetime) -> None:
    _delete_paths(list((app.photos or {}).values()))
    app.photos = {}
    app.name = REMOVED
    app.permit_number = app.national_id = None
    app.home_area = app.guarantor_name = app.guarantor_phone = None
    app.purged_at = now


def _coarsen_check_ins(session: Session, cutoff: datetime) -> int:
    """Round exact check-in positions older than `cutoff` to 2 decimal places (about 1 km)."""
    rounded_lat = func.round(CheckIn.lat.cast(Numeric), 2)
    return session.execute(
        update(CheckIn)
        .where(CheckIn.done_at < cutoff, CheckIn.lat.is_not(None), CheckIn.lat != rounded_lat)
        .values(lat=rounded_lat, lng=func.round(CheckIn.lng.cast(Numeric), 2), accuracy_m=None)
    ).rowcount


def _purge_orders(session: Session, orders: list[Order], now: datetime) -> int:
    """Remove a finished order's location, directions, notes and photos."""
    if not orders:
        return 0
    ids = [o.id for o in orders]
    media = list(session.execute(select(Media).where(Media.order_id.in_(ids))).scalars())
    _delete_files(media)
    session.execute(delete(Media).where(Media.order_id.in_(ids)))
    for order in orders:
        order.drop_lat = order.drop_lng = None
        order.drop_text = None
        order.notes = None
        order.purged_at = now
    session.flush()
    return len(media)


def purge_old_data(session: Session, now: datetime | None = None) -> dict[str, int]:
    """Delete what we no longer need, DATA_RETENTION_DAYS after it stopped being needed."""
    now = now or utcnow()
    cutoff = now - timedelta(days=get_settings().data_retention_days)
    orders = list(
        session.execute(
            select(Order)
            .where(Order.status.in_(CLOSED), Order.updated_at < cutoff, Order.purged_at.is_(None))
            .limit(2000)
        ).scalars()
    )
    photos = _purge_orders(session, orders, now)
    messages = session.execute(
        update(WebhookEvent)
        .where(WebhookEvent.received_at < cutoff, ~WebhookEvent.raw.has_key("purged"))
        .values(raw=PURGED)
    ).rowcount
    alerts = session.execute(
        update(AdminAlert).where(AdminAlert.at < cutoff, ~AdminAlert.data.has_key("purged")).values(data=PURGED)
    ).rowcount
    stale = select(Conversation).where(Conversation.updated_at < cutoff, Conversation.context.has_key("photos"))
    for conversation in session.execute(stale).scalars():
        discard_context_files(conversation)
    conversations = session.execute(
        update(Conversation)
        .where(Conversation.updated_at < cutoff, or_(Conversation.step.is_not(None), Conversation.context != {}))
        .values(step=None, context={})
    ).rowcount
    turned_down = list(
        session.execute(
            select(RiderApplication).where(
                RiderApplication.status == ApplicationStatus.REJECTED,
                RiderApplication.decided_at < cutoff,
                RiderApplication.purged_at.is_(None),
            )
        ).scalars()
    )
    for app in turned_down:
        _purge_application(app, now)
    shops_turned_down = list(
        session.execute(
            select(Merchant).where(
                Merchant.status == MerchantStatus.REJECTED,
                Merchant.reviewed_at < cutoff,
                (func.jsonb_array_length(Merchant.sample_photos) > 0) | Merchant.id_number.is_not(None),
            )
        ).scalars()
    )
    for merchant in shops_turned_down:
        _delete_paths(list(merchant.sample_photos or []))
        merchant.sample_photos = []
        _forget_shop_id(merchant)
    admin_events = session.execute(
        delete(AdminEvent).where(AdminEvent.at < now - timedelta(days=ADMIN_EVENT_DAYS))
    ).rowcount
    check_ins = _coarsen_check_ins(session, now - timedelta(days=get_settings().checkin_exact_days))
    session.flush()
    result = {"orders": len(orders), "photos": photos, "messages": messages, "alerts": alerts,
              "conversations": conversations, "applications": len(turned_down), "check_ins": check_ins,
              "shops_turned_down": len(shops_turned_down), "admin_events": admin_events}  # fmt: skip
    log.info("data clean-up: %s", result)
    return result


# --- A person's own data --------------------------------------------------------------------


def _mentions(phone: str):
    """Stored webhook rows that contain this number."""
    return cast(WebhookEvent.raw, String).contains(phone.lstrip("+"))


def describe(session: Session, phone: str) -> str:
    """What we hold about a phone number, for answering an access request."""
    merchant = session.execute(select(Merchant).where(Merchant.phone == phone)).scalar_one_or_none()
    rider = session.execute(select(Rider).where(Rider.phone == phone)).scalar_one_or_none()
    as_customer = session.execute(select(func.count(Order.id)).where(Order.customer_phone == phone)).scalar_one()
    receipts = session.execute(select(func.count(Receipt.id)).where(Receipt.recipient_phone == phone)).scalar_one()
    deposits = session.execute(select(func.count(Deposit.id)).where(Deposit.payer_phone == phone)).scalar_one()
    messages = session.execute(select(func.count(WebhookEvent.id)).where(_mentions(phone))).scalar_one()
    has_chat = session.get(Conversation, phone) is not None

    lines = [f"*Data held for {phone}*"]
    if merchant:
        lines.append(
            f"Shop: {merchant.shop_name}; owner {merchant.owner_name}; sells {merchant.sells or '-'}; "
            f"pickup {merchant.pickup_text or '-'} (pin {'yes' if merchant.pickup_lat else 'no'}); "
            f"TIN {merchant.tin or 'none'}; status {merchant.status}; "
            f"product photos {len(merchant.sample_photos or [])}"
        )
        if merchant.id_number:
            lines.append(
                f"ID of the person behind the shop: {merchant.id_name} ({merchant.id_role}), "
                f"{merchant.id_type} {merchant.id_number}, with a photo of it"
            )
        shop_orders = session.execute(select(func.count(Order.id)).where(Order.merchant_id == merchant.id)).scalar_one()
        lines.append(f"Deliveries booked by the shop: {shop_orders}")
    if rider:
        lines.append(
            f"Rider: {rider.name}; permit {rider.permit_number or '-'}; ID {rider.national_id or '-'}; "
            f"lives in {rider.home_area or '-'}; "
            f"guarantor {rider.guarantor_name or '-'} {rider.guarantor_phone or ''}".rstrip()
        )
        shifts = session.execute(select(func.count(Shift.id)).where(Shift.rider_id == rider.id)).scalar_one()
        check_ins = session.execute(
            select(func.count(CheckIn.id)).where(CheckIn.rider_id == rider.id, CheckIn.lat.is_not(None))
        ).scalar_one()
        lines.append(f"Shifts: {shifts}; check-in locations: {check_ins}")
    applications = session.execute(
        select(func.count(RiderApplication.id)).where(RiderApplication.phone == phone)
    ).scalar_one()
    if applications:
        lines.append(f"Rider applications (with ID photos): {applications}")
    signups = list(session.execute(select(Signup).where(Signup.phone == phone).order_by(Signup.id)).scalars())
    for signup in signups:
        lines.append(
            f"Website sign-up ({signup.kind}): {signup.name}"
            + (f"; shop {signup.shop_name}" if signup.shop_name else "")
            + (f"; sells {signup.sells}" if signup.sells else "")
            + (f"; area {signup.area}" if signup.area else "")
        )
    lines.append(f"Deliveries to this number: {as_customer}")
    lines.append(f"Receipts addressed to it: {receipts} (kept: financial records)")
    lines.append(f"Mobile Money payments from it: {deposits} (kept: financial records)")
    lines.append(f"Stored WhatsApp messages mentioning it: {messages}")
    lines.append(f"Conversation state: {'yes' if has_chat else 'none'}")
    return "\n".join(lines)


class ForgetRefused(Exception):
    pass


def forget(session: Session, phone: str, now: datetime | None = None) -> str:
    """Delete what we hold about a phone number, except receipts and payment records.

    Refused while the person has a delivery in progress: finish or cancel it first.
    """
    now = now or utcnow()
    merchant = session.execute(select(Merchant).where(Merchant.phone == phone)).scalar_one_or_none()
    rider = session.execute(select(Rider).where(Rider.phone == phone)).scalar_one_or_none()

    open_q = select(func.count(Order.id)).where(Order.status.in_(OPEN))
    busy = session.execute(open_q.where(Order.customer_phone == phone)).scalar_one()
    if merchant:
        busy += session.execute(open_q.where(Order.merchant_id == merchant.id)).scalar_one()
    if rider:
        busy += session.execute(open_q.where(Order.rider_id == rider.id)).scalar_one()
    if busy:
        raise ForgetRefused(f"{busy} delivery(ies) still in progress for this number; finish or cancel them first")

    done = []
    as_customer = list(session.execute(select(Order).where(Order.customer_phone == phone)).scalars())
    if as_customer:
        _purge_orders(session, as_customer, now)
        for order in as_customer:
            order.customer_name = REMOVED
            order.customer_phone = "removed"
        done.append(f"{len(as_customer)} delivery(ies) to this number: name, number, location and photos removed")
    if merchant:
        merchant.owner_name = REMOVED
        merchant.sells = None
        merchant.pickup_text = None
        merchant.pickup_lat = merchant.pickup_lng = None
        merchant.tin = None
        _delete_paths(list(merchant.sample_photos or []))
        merchant.sample_photos = []
        _forget_shop_id(merchant)
        merchant.status = "SUSPENDED"
        merchant.active = False
        merchant.phone = f"removed-m{merchant.id}"
        done.append(f"shop {merchant.shop_name}: closed, owner and pickup details, ID and product photos removed")
    if rider:
        rider.name = REMOVED
        rider.permit_number = rider.national_id = None
        rider.home_area = rider.guarantor_name = rider.guarantor_phone = None
        rider.active = rider.on_shift = False
        rider.phone = f"removed-r{rider.id}"
        rider.bike_id = rider.rotation_group = None
        open_shifts = select(Shift).where(Shift.rider_id == rider.id, Shift.ended_at.is_(None))
        for shift in session.execute(open_shifts).scalars():
            shift.ended_at, shift.end_reason = now, "admin"
        located = session.execute(
            update(CheckIn).where(CheckIn.rider_id == rider.id, CheckIn.lat.is_not(None))
            .values(lat=None, lng=None, accuracy_m=None)
        ).rowcount  # fmt: skip
        done.append("rider account: closed, name and documents removed"
                    + (f"; {located} check-in location(s) deleted" if located else ""))  # fmt: skip
    applications = list(
        session.execute(
            select(RiderApplication).where(RiderApplication.phone == phone, RiderApplication.purged_at.is_(None))
        ).scalars()
    )
    for app in applications:
        _purge_application(app, now)
        app.phone = "removed"
        if app.status == ApplicationStatus.SUBMITTED:
            app.status, app.decided_at, app.reason = ApplicationStatus.REJECTED, now, "data deleted on request"
    if applications:
        done.append(f"{len(applications)} rider application(s): details and ID photos deleted")
    signups = session.execute(delete(Signup).where(Signup.phone == phone)).rowcount
    if signups:
        done.append(f"{signups} website sign-up(s) deleted")
    messages = session.execute(update(WebhookEvent).where(_mentions(phone)).values(raw=PURGED)).rowcount
    if messages:
        done.append(f"{messages} stored WhatsApp message(s) deleted")
    conversation = session.get(Conversation, phone)
    if conversation is not None:
        discard_context_files(conversation)
        session.execute(delete(Conversation).where(Conversation.phone == phone))
        done.append("conversation state deleted")
    session.flush()
    if not done:
        return f"We hold nothing about {phone} apart from any receipts and payments."
    return (
        "Deleted for " + phone + ":\n• " + "\n• ".join(done) + "\nKept: receipts and payment records (required by law)."
    )
