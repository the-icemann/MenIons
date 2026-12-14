"""Turn the order state machine's side effects into queued messages.

orders.transition() and create_order() return SideEffects instead of sending anything. The
bots pass them here; the messages go out after the transaction commits (app.messaging).
`actor_phone` is the person who made the change: they get the bot's own reply, so
notifications addressed to them are skipped (receipts are still sent).
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import eta
from app.bots.common import box, chat_link, local_phone, maps_link, receipt_link
from app.clock import utcnow
from app.config import get_settings
from app.models import AdminAlert, Conversation, Merchant, Order, Receipt, Rider
from app.orders import SideEffect
from app.plans import priority_riders
from app.privacy import privacy_link
from app.receipts import TITLES
from app.whatsapp import templates
from app.whatsapp.templates import Template


def notify_admins(session: Session, text: str) -> None:
    for phone in get_settings().admin_phone_list:
        box(session).text(phone, text)


def job_card(order: Order, merchant: Merchant) -> str:
    lines = [
        f"🛵 Job {order.code}",
        f"Pick up: {merchant.shop_name}, {local_phone(merchant.phone)}",
        f"   {merchant.pickup_text or ''}".rstrip(),
        f"   {maps_link(merchant.pickup_lat, merchant.pickup_lng)}",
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


def _riders_to_offer(session: Session, merchant: Merchant) -> list[Rider]:
    """Riders on shift who may take new jobs now (checked in when CHECKIN_MODE=strict, and not
    in the last minutes of a rostered shift). A merchant's priority riders come first, when
    they're on shift: with the rotation, they often aren't."""
    from app import shifts

    now = utcnow()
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

        elif kind == "notify_riders_job_available":
            riders = _riders_to_offer(session, merchant)
            text = (
                f"🆕 Job {order.code}\nPick up: {merchant.shop_name}, {merchant.pickup_text or ''}\n"
                f"Deliver: {order.drop_text or maps_link(order.drop_lat, order.drop_lng)}\n"
                f"Package: {order.package}\n\nFirst to accept gets it."
            )
            for r in riders:
                box(session).buttons(r.phone, text, [(f"acc:{order.id}", "Accept job")], optional=True)
            tell(
                merchant.phone,
                f"📍 {order.customer_name} shared their location for {order.code}. Finding a rider…",
                optional=True,
            )
            if not riders:
                session.add(AdminAlert(kind="no_rider_on_shift", order_id=order.id, data={"order_code": order.code}))
                notify_admins(
                    session,
                    f"⚠️ {order.code} is ready but no rider is on shift. Assign: /assign {order.code} <rider phone>",
                )

        elif kind == "notify_rider_assigned":
            if rider:
                box(session).buttons(rider.phone, job_card(order, merchant), [(f"pu:{order.id}", "Picked up")])

        elif kind == "notify_merchant_rider_assigned":
            if rider:
                tell(
                    merchant.phone,
                    f"🛵 {rider.name} ({local_phone(rider.phone)}) is coming to pick up {order.code} "
                    f"for {order.customer_name}.",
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
                    f"📦 {order.code} picked up by {rider.name}, on the way to {order.customer_name}.{expect}",
                    optional=True,
                )

        elif kind == "notify_admin_delivery_failed":
            notify_admins(
                session,
                f"⚠️ Delivery failed: {order.code} ({merchant.shop_name} → {order.customer_name}). "
                f"Rider: {rider.name if rider else '-'}.\nReschedule: /reschedule {order.code}  Cancel: /cancel {order.code}",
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
