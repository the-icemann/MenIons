"""Customers: share the delivery location for their order, add directions, ask where it is."""

from __future__ import annotations

import re

from sqlalchemy import case, select
from sqlalchemy.orm import Session

from app import orders, service_area
from app.bots import effects
from app.bots.common import STATUS_LABELS, box, clear, ctx, go, local_phone, step_of, text_of
from app.events import InboundEvent, LocationShared
from app.models import Actor, AdminAlert, AreaCheck, Conversation, Merchant, Order, OrderStatus, Rider
from app.orders import InvalidTransition, TransitionConditionFailed
from app.router import CLOSED_STATUSES

S = OrderStatus
_CODE = re.compile(r"\bMNI-\d{4,}\b", re.IGNORECASE)


def _open_orders(session: Session, phone: str) -> list[Order]:
    # Orders still waiting for a location first, then the newest.
    return list(
        session.execute(
            select(Order)
            .where(Order.customer_phone == phone, Order.status.not_in(CLOSED_STATUSES))
            .order_by(case((Order.status == S.BOOKED, 0), else_=1), Order.id.desc())
        ).scalars()
    )


def _pick(session: Session, event: InboundEvent, conversation: Conversation) -> Order | None:
    found = _open_orders(session, conversation.phone)
    if not found:
        return None
    mentioned = _CODE.search(text_of(event))
    if mentioned:
        for order in found:
            if order.code == mentioned.group(0).upper():
                return order
    remembered = ctx(conversation).get("order_id")
    if remembered and not isinstance(event, LocationShared):
        for order in found:
            if order.id == remembered:
                return order
    return found[0]


def _status_text(session: Session, order: Order) -> str:
    merchant = session.get(Merchant, order.merchant_id)
    if order.status == S.BOOKED and order.area_check == AreaCheck.REVIEW:
        return (f"*{order.code}* from {merchant.shop_name}: your location is just outside the area we serve, so our "
                "office is checking it. We'll message you as soon as they decide.")  # fmt: skip
    lines = [f"*{order.code}* from {merchant.shop_name}: {STATUS_LABELS[S(order.status)]}."]
    if order.rider_id:
        rider = session.get(Rider, order.rider_id)
        lines.append(f"Rider: {rider.name}, {local_phone(rider.phone)}.")
    eta_text = effects.arrival(order, merchant, picked_up=order.status == S.PICKED_UP)
    if order.status in (S.READY, S.ASSIGNED) and eta_text:
        lines.append(f"Estimated arrival: {eta_text}.")
    elif order.status == S.PICKED_UP and eta_text:
        lines.append(f"From the shop it usually takes {eta_text}.")
    if order.status in (S.READY, S.ASSIGNED, S.PICKED_UP):
        lines.append(f"Your delivery code is *{order.drop_code}*. Give it to the rider only once you have the parcel.")
    return "\n".join(lines)


def ready_text(order: Order, merchant: Merchant, thanks: str = "📍 Thank you!") -> str:
    """To the customer once the order goes to riders: their delivery code."""
    eta_text = effects.arrival(order, merchant, picked_up=False)
    expect = f" Estimated arrival: {eta_text}." if eta_text else ""
    return (
        f"{thanks} We're finding a rider for {order.code}.{expect}\n\n"
        f"Your delivery code is *{order.drop_code}*. Give it to the rider only once you have the parcel.\n\n"
        "To help the rider, you can type directions now (landmark, gate colour, floor)."
    )


def _refuse_outside(session, order, merchant, phone, area, at) -> None:
    """Too far outside the service area: cancelled, and the shop gets its drop back."""
    order.area_check = AreaCheck.OUTSIDE
    side_effects = orders.transition(session, order, S.CANCELLED, Actor.SYSTEM, at=at,
                                     data={"reason": "outside_service_area", "metres_outside": area.metres_outside})  # fmt: skip
    box(session).text(
        phone,
        f"Sorry, we can't deliver {order.code} there: that location is {area.distance_text} outside the area we "
        f"serve, {service_area.AREA_NAME}. {merchant.shop_name} has been told, so you can agree another way.",
    )
    effects.run(session, side_effects, actor_phone=phone)


def flag_for_review(session, order, merchant, area, at) -> None:
    """Tell the office a drop location is just outside the area: they allow or refuse it."""
    session.add(AdminAlert(kind="area_review", order_id=order.id, at=at, data={
        "order_code": order.code, "metres_outside": area.metres_outside, "shop": merchant.shop_name,
    }))  # fmt: skip
    effects.notify_admins(
        session,
        f"📍 {order.code} for {merchant.shop_name}: the customer's location is {area.distance_text} outside "
        "Kampala's service area. Allow or refuse it on the dashboard (Approvals).",
    )


def _hold_for_review(session, order, merchant, phone, area, at) -> None:
    """Just outside the service area: an owner or admin decides on the dashboard."""
    first = order.area_check != AreaCheck.REVIEW
    order.area_check = AreaCheck.REVIEW
    order.updated_at = at
    box(session).text(
        phone,
        f"📍 Thanks! That location is just outside the area we usually serve, so our office is checking "
        f"{order.code}. We'll message you as soon as they decide. If you're actually somewhere else in "
        "Kampala, share that location instead.",
    )
    if first:
        flag_for_review(session, order, merchant, area, at)
        box(session).text(
            merchant.phone,
            f"📍 {order.customer_name}'s location for {order.code} is just outside the area we serve. Our office is "
            "checking it and will let you know.",
            optional=True,
        )


def handle_customer(session: Session, event: InboundEvent, conversation: Conversation) -> None:
    phone, out = conversation.phone, box(session)
    order = _pick(session, event, conversation)
    if order is None:
        clear(conversation)
        out.text(phone, "We don't have an open delivery for this number.")
        return
    merchant = session.get(Merchant, order.merchant_id)

    if order.status == S.BOOKED:
        if not isinstance(event, LocationShared) and order.area_check == AreaCheck.REVIEW:
            go(conversation, "c:pin", order_id=order.id)  # a new location is still welcome
            out.text(phone, _status_text(session, order))
            return
        if not isinstance(event, LocationShared):
            go(conversation, "c:pin", order_id=order.id)
            out.location_request(phone, effects.customer_location_request(order, merchant))
            return
        order.drop_lat, order.drop_lng = event.lat, event.lng
        named = ", ".join(p for p in (event.name, event.address) if p)
        if named:
            order.drop_text = named[:200]
        area = service_area.check(event.lat, event.lng)
        if area.where == service_area.Where.OUTSIDE:
            _refuse_outside(session, order, merchant, phone, area, event.received_at)
            clear(conversation)
            return
        if area.where == service_area.Where.EDGE:
            _hold_for_review(session, order, merchant, phone, area, event.received_at)
            go(conversation, "c:pin", order_id=order.id)
            return
        order.area_check = None  # a new location inside, after one that was being checked
        try:
            side_effects = orders.transition(session, order, S.READY, Actor.CUSTOMER, at=event.received_at)
        except (InvalidTransition, TransitionConditionFailed):
            out.text(phone, _status_text(session, order))
            return
        go(conversation, "c:directions", order_id=order.id)
        out.text(phone, ready_text(order, merchant))
        effects.run(session, side_effects, actor_phone=phone)
        return

    text = text_of(event)
    if step_of(conversation, "c:") == "c:directions" and text and ctx(conversation).get("order_id") == order.id:
        if order.status in (S.READY, S.ASSIGNED):
            order.drop_text = (f"{order.drop_text} · {text}" if order.drop_text else text)[:400]
            clear(conversation)
            out.text(phone, "👍 Thanks, the rider will see your directions.")
            return
    clear(conversation)
    out.text(phone, _status_text(session, order))
