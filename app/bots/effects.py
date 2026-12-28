"""Turn the order state machine's side effects into queued messages.

orders.transition() and create_order() return SideEffects instead of sending anything. The
bots pass them here; the messages go out after the transaction commits (app.messaging).
`actor_phone` is the person who made the change: they get the bot's own reply, so
notifications addressed to them are skipped (receipts are still sent).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import eta, service_area
from app.bots.common import box, chat_link, local_phone, maps_link, receipt_link
from app.clock import utcnow
from app.config import get_settings
from app.models import AdminAlert, AreaCheck, Conversation, Merchant, Order, OrderStatus, Receipt, Rider
from app.orders import AT_OFFICE, SideEffect, handed_back_by
from app.plans import priority_riders
from app.privacy import privacy_link
from app.receipts import TITLES
from app.whatsapp import templates
from app.whatsapp.templates import Template


def notify_admins(session: Session, text: str, kind: str | None = None, **about) -> None:
    """Tell the admins on WhatsApp. With a kind (app/office.NOTICES), it's also kept on the
    dashboard, tied to the rider, order or merchant given in `about`."""
    for phone in get_settings().admin_phone_list:
        box(session).text(phone, text)
    if kind is not None:
        from app import office

        office.record(session, kind, text, **about)


def job_buttons(order: Order) -> list[tuple[str, str]]:
    """What the rider of this job can do next."""
    if order.status == OrderStatus.ASSIGNED:
        return [(f"pu:{order.id}", "Picked up"), (f"gb:{order.id}", "Can't do it")]
    return [(f"arr:{order.id}", "I've arrived"), (f"dl:{order.id}", "Delivered"), (f"fl:{order.id}", "Couldn't deliver")]


def collect_point(session: Session, order: Order, merchant: Merchant) -> tuple[str, float | None, float | None]:
    """Where the rider collects the parcel: (place, lat, lng). The shop, unless it has left it."""
    if order.collect_from == AT_OFFICE:
        lat, lng = get_settings().office_pin or (None, None)
        return "the Menions office", lat, lng
    if order.collect_from:
        holder = session.get(Rider, int(order.collect_from.removeprefix("rider:")))
        if holder.id == order.rider_id:
            return "you already have the parcel", None, None
        return f"our rider {holder.name}, {local_phone(holder.phone)} (call them to meet)", None, None
    return merchant.shop_name, merchant.pickup_lat, merchant.pickup_lng


def job_card(session: Session, order: Order, merchant: Merchant) -> str:
    place, lat, lng = collect_point(session, order, merchant)
    at_shop = order.collect_from is None
    lines = [
        f"🛵 Job {order.code}",
        f"Pick up: {place}" + (f", {local_phone(merchant.phone)}" if at_shop else ""),
        f"   {merchant.pickup_text or ''}".rstrip() if at_shop else "",
        f"   {maps_link(lat, lng)}",
        "" if at_shop else f"Sent by: {merchant.shop_name}, {local_phone(merchant.phone)}",
        f"Package: {order.package}",
        f"Deliver to: {order.customer_name}, {local_phone(order.customer_phone)}",
        f"   {order.drop_text or ''}".rstrip(),
        f"   {maps_link(order.drop_lat, order.drop_lng)}",
    ]
    if order.notes:
        lines.append(f"Notes: {order.notes}")
    return "\n".join(line for line in lines if line.strip())


def arrival(order: Order, merchant: Merchant, *, picked_up: bool) -> str:
    """'about 20–40 min', or '' if a pin is missing."""
    minutes = eta.estimate_minutes(
        (merchant.pickup_lat, merchant.pickup_lng), (order.drop_lat, order.drop_lng), picked_up=picked_up
    )
    return eta.describe(minutes)


def customer_location_request(order: Order, merchant: Merchant) -> str:
    return (
        f"Hi {order.customer_name} 👋 {merchant.shop_name} is sending you {order.package} "
        f"with Menions (order {order.code}).\n\n"
        "Where should our rider bring it? Tap *Send location* and choose where you are, "
        "or 📎 → Location.\n\n"
        f"We use your number and location only for this delivery: {privacy_link()}"
    )


def code_heads_up(order: Order) -> str:
    """To the shop, just before the code message: what to do with it, and why."""
    return (
        f"⚠️ *IMPORTANT: forward the next message to {order.customer_name} now.*\n\n"
        f"It holds their *delivery code*. The rider hands over the parcel only when {order.customer_name} "
        "tells them this code: without it, the delivery can't be finished and the parcel comes back.\n\n"
        "Press and hold the message → *Forward*, or copy it into your chat with them."
    )


def code_for_customer(order: Order, merchant: Merchant) -> str:
    """Written to the customer, for the shop to forward as it is: nothing in it is meant for the shop."""
    return (
        f"📦 Hello {order.customer_name}, your parcel from *{merchant.shop_name}* is being delivered by Menions "
        f"(order {order.code}).\n\n"
        f"🔑 Your delivery code: *{order.drop_code}*\n\n"
        "Tell the rider this code *only once the parcel is in your hands*. Never share it before, or with anyone else."
    )


def booking_link_message(order: Order) -> str:
    link = chat_link(order.code)
    if link:
        how = f"Send your customer this link. It opens WhatsApp with a message to us:\n{link}"
    else:
        how = f"Ask your customer to send *{order.code}* to this WhatsApp number."
    if order.customer_agreed_at is not None:
        also = "If we can already reach them on WhatsApp, we've asked them too."
    else:
        also = "We won't message them until they write to us, so please send it now."
    return f"{how}\n\nWhen they share their location we'll get a rider. {also}"


def may_message_customer(session: Session, order: Order) -> bool:
    """WhatsApp's rules: only write to someone who agreed to it. Either the shop told us this
    customer agreed, or they have written to us themselves since the booking."""
    if order.customer_agreed_at is not None:
        return True
    wrote = session.execute(
        select(Conversation.last_inbound_at).where(Conversation.phone == order.customer_phone)
    ).scalar()
    return wrote is not None and wrote >= order.created_at


def offer_text(session: Session, order: Order, merchant: Merchant) -> str:
    place, _, _ = collect_point(session, order, merchant)
    where = f"{place}, {merchant.pickup_text or ''}" if order.collect_from is None else place
    return (
        f"Pick up: {where}\nDeliver: {order.drop_text or maps_link(order.drop_lat, order.drop_lng)}\n"
        f"Package: {order.package}"
    )


def offer(session: Session, order: Order, merchant: Merchant, at: datetime | None = None) -> list[Rider]:
    """Offer a waiting job to every rider who can take it, except those who gave it back."""
    refused = handed_back_by(session, order)
    riders = [r for r in _riders_to_offer(session, merchant, at) if r.id not in refused]
    text = f"🆕 Job {order.code}\n{offer_text(session, order, merchant)}\n\nFirst to accept gets it."
    for r in riders:
        box(session).buttons(r.phone, text, [(f"acc:{order.id}", "Accept job")], optional=True)
    return riders


def _riders_to_offer(session: Session, merchant: Merchant, at: datetime | None = None) -> list[Rider]:
    """Riders on shift who may take new jobs now (checked in when CHECKIN_MODE=strict, and not
    in the last minutes of a rostered shift). A merchant's priority riders come first, when
    they're on shift: with the rotation, they often aren't."""
    from app import shifts

    now = at or utcnow()
    riders = [
        r
        for r in session.execute(
            select(Rider).where(Rider.active.is_(True), Rider.on_shift.is_(True)).order_by(Rider.id)
        ).scalars()
        if shifts.can_get_offers(session, r, now)
    ]
    first = set(priority_riders(merchant))
    return sorted(riders, key=lambda r: (r.id not in first, r.id))


def run(session: Session, effects: list[SideEffect], actor_phone: str | None = None) -> None:
    for effect in effects:
        order = session.get(Order, effect.order_id)
        merchant = session.get(Merchant, order.merchant_id)
        rider = session.get(Rider, order.rider_id) if order.rider_id else None

        def tell(
            phone: str | None, text: str, *, optional: bool = False, template: tuple[Template, list[str]] | None = None
        ) -> None:
            if phone and phone != actor_phone:
                box(session).text(phone, text, optional=optional).template = template

        kind = effect.kind
        if kind == "send_receipt":
            receipt = session.get(Receipt, effect.receipt_id)
            if receipt.recipient_phone:
                title = TITLES.get(receipt.type, "Receipt")
                box(session).text(
                    receipt.recipient_phone,
                    f"🧾 {title} {receipt.number} for {order.code}:\n{receipt_link(receipt)}",
                    receipt_id=receipt.id,
                ).use_template(templates.RECEIPT, title, receipt.number, order.code, receipt_link(receipt))

        elif kind == "notify_customer_booked":
            # Usually outside the 24-hour window: the merchant also gets a link to pass on.
            if order.customer_phone != actor_phone and may_message_customer(session, order):
                box(session).location_request(
                    order.customer_phone, customer_location_request(order, merchant), optional=True
                ).use_template(
                    templates.DELIVERY_LOCATION, order.customer_name, merchant.shop_name, order.code, privacy_link()
                )

        elif kind in ("notify_riders_job_available", "notify_riders_job_back"):
            riders = offer(session, order, merchant)
            if kind == "notify_riders_job_available":
                news = f"📍 {order.customer_name} shared their location for {order.code}. Finding a rider…"
            else:
                news = f"🔄 We're finding another rider for {order.code} to {order.customer_name}."
            tell(merchant.phone, news, optional=True)
            if not riders:
                session.add(AdminAlert(kind="no_rider_on_shift", order_id=order.id, data={"order_code": order.code}))
                on_shift = session.execute(
                    select(Rider.id).where(Rider.active.is_(True), Rider.on_shift.is_(True)).limit(1)
                ).scalar()
                why = "no rider on shift can take it now" if on_shift else "no rider is on shift"
                notify_admins(session, f"⚠️ {order.code} is ready but {why}. Assign: /assign {order.code} <rider phone>")

        elif kind == "notify_rider_assigned":
            if rider:
                box(session).buttons(rider.phone, job_card(session, order, merchant), job_buttons(order))

        elif kind == "notify_rider_job_taken":
            before = session.get(Rider, effect.rider_id)
            text = f"🔄 The office took {order.code} off your jobs."
            if order.collect_from == f"rider:{before.id}" and rider:
                text += (
                    f" Please keep the parcel safe and hand it to {rider.name}, {local_phone(rider.phone)}: "
                    "they'll call you to meet."
                )
            elif order.collect_from == AT_OFFICE:
                text += " If you still have the parcel, bring it to the office."
            else:
                text += " You don't need to collect it."
            tell(before.phone, text)

        elif kind == "notify_merchant_rider_assigned":
            if rider:
                who = f"{rider.name} ({local_phone(rider.phone)})"
                tell(
                    merchant.phone,
                    f"🛵 {who} is coming to pick up {order.code} for {order.customer_name}."
                    if order.collect_from is None
                    else f"🔄 {who} is now delivering {order.code} to {order.customer_name}.",
                    optional=True,
                )

        elif kind == "notify_customer_picked_up":
            if rider:
                eta_text = arrival(order, merchant, picked_up=True)
                expect = f"\nExpected in {eta_text}." if eta_text else ""
                tell(
                    order.customer_phone,
                    f"📦 Your parcel from {merchant.shop_name} ({order.code}) is on the way with "
                    f"{rider.name}, {local_phone(rider.phone)}.{expect}\n\n"
                    f"Your delivery code is *{order.drop_code}*. Give it to the rider only once you have the parcel.",
                    template=(
                        templates.PARCEL_ON_THE_WAY,
                        [order.code, merchant.shop_name, rider.name, local_phone(rider.phone)],
                    ),
                )
                tell(
                    merchant.phone,
                    f"📦 {order.code} picked up by {rider.name}, on the way to {order.customer_name}.{expect}\n\n"
                    f"🔑 Has {order.customer_name} got their delivery code *{order.drop_code}*? If you haven't "
                    "forwarded it yet, send it now: the rider can't hand over the parcel without it.",
                    optional=True,
                )

        elif kind == "notify_admin_delivery_failed":
            from app import parcels  # it imports this module's neighbours

            notify_admins(
                session,
                f"⚠️ Delivery failed: {order.code} ({merchant.shop_name} → {order.customer_name}). "
                f"Rider: {rider.name if rider else '-'}. {parcels.failure_summary(session, order)}\n"
                f"Review it, and track the parcel back: {get_settings().public_base_url.rstrip('/')}/admin/orders/{order.id}",
            )

        elif kind == "notify_order_cancelled" and order.area_check in (AreaCheck.OUTSIDE, AreaCheck.REFUSED):
            back = " Your drop has been given back." if not order.drop_used else ""
            tell(
                merchant.phone,
                f"❌ Order {order.code} for {order.customer_name} was cancelled: their location is outside the area we "
                f"deliver to ({service_area.AREA_NAME}).{back}",
                template=(templates.ORDER_CANCELLED, [order.code, f"for {order.customer_name}"]),
            )
            if may_message_customer(session, order):
                tell(
                    order.customer_phone,
                    f"Sorry, we can't deliver {order.code} from {merchant.shop_name}: your location is outside the "
                    f"area we deliver to ({service_area.AREA_NAME}). {merchant.shop_name} has been told.",
                    optional=True,
                )

        elif kind == "notify_order_cancelled":
            for phone, whose in (
                (order.customer_phone, f"from {merchant.shop_name}"),
                (merchant.phone, f"for {order.customer_name}"),
            ):
                if phone == order.customer_phone and not may_message_customer(session, order):
                    continue
                tell(
                    phone,
                    f"Order {order.code} {whose} was cancelled.",
                    optional=True,
                    template=(templates.ORDER_CANCELLED, [order.code, whose]),
                )
            if rider:
                tell(
                    rider.phone,
                    f"❌ Job {order.code} was cancelled. Don't pick it up; if you have it, return it to {merchant.shop_name}.",
                )


def send_receipts(session: Session, receipts: list[Receipt], about: str) -> None:
    """For receipts not tied to an order (a plan purchase)."""
    for receipt in receipts:
        if receipt.recipient_phone:
            title = TITLES.get(receipt.type, "Receipt")
            box(session).text(
                receipt.recipient_phone,
                f"🧾 {title} {receipt.number} for {about}:\n{receipt_link(receipt)}",
                receipt_id=receipt.id,
            ).use_template(templates.RECEIPT, title, receipt.number, about, receipt_link(receipt))
