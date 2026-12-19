"""A failed parcel's trail, so a dispute can be settled from the record.

1. Arrival. At the customer's place the rider taps *I've arrived* and opens a one-time GPS link
   (the shift check-in page). The distance to the customer's pin is kept, and the office sees it
   on the dashboard only (an admin_alerts card, no WhatsApp). A rider can't mark a delivery failed
   without this check-in (orders.transition); one far from the pin is allowed, but flagged.
2. The way back. A failed parcel starts WITH_RIDER. The rider brings it to the office and taps
   *Parcel at office* (GPS again, against the office pin): DROPPED_OFF. Someone at the office
   confirms they have it (RECEIVED), then: another try (REDELIVERY, a normal reschedule), the shop
   collects it (SHOP_COLLECTS) or we take it back (WE_RETURN), and finally BACK_WITH_SHOP. A
   parcel still with the rider after RETURN_OVERDUE is flagged on the dashboard every hour.
3. The review. The office looks at each failure (arrival distance, reason, photos) and either
   gives the drop back (it returns to the plan it came from, if that plan is still running) or
   keeps it used, with a reason. The shop is told either way. A re-delivery then uses a drop only
   if the order no longer holds one (orders.transition).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import eta, orders, plans, shifts
from app.bots.common import box, maps_link
from app.clock import kampala_date
from app.config import get_settings
from app.models import (
    Actor,
    AdminAlert,
    CheckIn,
    EventKind,
    FailureReview,
    Merchant,
    Order,
    OrderStatus,
    ParcelReturn,
    Rider,
)

S, R = OrderStatus, ParcelReturn
# A check-in further than this from the customer's pin (or the office) is flagged for the office.
# Generous: phones in Kampala are often 20-100 m off, and shops often pin customers roughly.
ARRIVAL_RADIUS_M = 150
RETURN_OVERDUE = timedelta(hours=2)
REPEAT_AFTER = timedelta(hours=1)

# The office's next steps, from each step of the way back.
NEXT_STEPS: dict[str, tuple[str, ...]] = {
    R.WITH_RIDER: ("received",),
    R.DROPPED_OFF: ("received",),
    R.RECEIVED: ("redeliver", "shop_collects", "we_return"),
    R.SHOP_COLLECTS: ("back_with_shop",),
    R.WE_RETURN: ("back_with_shop",),
}
STEP_LABELS = {
    R.WITH_RIDER: "With the rider, on the way back to the office",
    R.DROPPED_OFF: "Rider checked in at the office with it: confirm you have it",
    R.RECEIVED: "At the office",
    R.SHOP_COLLECTS: "At the office: the shop was told to collect it",
    R.WE_RETURN: "On its way back to the shop",
    R.BACK_WITH_SHOP: "Back with the shop",
    R.REDELIVERY: "Sent out again",
}


class ParcelError(Exception):
    pass


def distance_text(metres: int | None) -> str:
    if metres is None:
        return "no pin to compare"
    return f"{metres / 1000:.1f} km" if metres >= 1000 else f"{metres} m"


def _far(metres: int | None, accuracy_m: float | None) -> bool:
    """Too far to be there, allowing for what the phone says its GPS is off by (up to 500 m)."""
    if metres is None:
        return False
    return metres > ARRIVAL_RADIUS_M + min(accuracy_m or 0, 500)


def _event(session: Session, order: Order, kind: str, actor: str, actor_id, at: datetime, **data) -> None:
    orders._record(session, order, kind=kind, from_status=order.status, to_status=order.status,
                   actor=actor, actor_id=actor_id, at=at, data=data)  # fmt: skip


def _alert(session: Session, kind: str, order: Order, rider: Rider | None, at: datetime, **data) -> None:
    data = {"order_code": order.code, "rider": rider.name if rider else None, **data}
    session.add(AdminAlert(kind=kind, order_id=order.id, rider_id=rider.id if rider else None, at=at, data=data))


def _lock(session: Session, order: Order) -> Order:
    session.flush()
    return session.execute(
        select(Order).where(Order.id == order.id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one()


# --- The rider's check-ins ----------------------------------------------------------------------


def _check_in(session: Session, order: Order, rider: Rider, purpose: str, at: datetime) -> CheckIn:
    """The rider's open link for this, or a new one: tapping twice doesn't make two."""
    open_one = session.execute(
        select(CheckIn).where(
            CheckIn.order_id == order.id, CheckIn.rider_id == rider.id, CheckIn.purpose == purpose,
            CheckIn.done_at.is_(None), CheckIn.expires_at > at,
        ).order_by(CheckIn.id.desc()).limit(1)
    ).scalar()  # fmt: skip
    if open_one is not None:
        return open_one
    ci = shifts.create_check_in(session, rider, shifts.open_shift(session, rider), at, purpose)
    ci.order_id = order.id
    session.flush()
    return ci


def ask_arrival(session: Session, order: Order, rider: Rider, at: datetime, *, before_failing: bool = False) -> None:
    done = orders.arrival(session, order, rider.id)
    if done is not None and not before_failing:
        box(session).buttons(
            rider.phone,
            f"📍 You already checked in at {order.customer_name}'s at {shifts.local_time(done.done_at)}. "
            "Hand over the parcel and type their code, or tap *Couldn't deliver*.",
            [(f"dl:{order.id}", "Delivered"), (f"fl:{order.id}", "Couldn't deliver")],
        )
        return
    link = shifts.check_in_link(_check_in(session, order, rider, "arrival", at))
    if before_failing:
        text = (
            f"📍 Before you mark {order.code} not delivered, check in where you are, at {order.customer_name}'s "
            f"place: open this link and tap *Allow*.\n{link}\n\nThen tap *Couldn't deliver* again."
        )
    else:
        text = f"📍 At {order.customer_name}'s place? Open this link and tap *Allow*:\n{link}"
    box(session).text(rider.phone, text)


def ask_parcel_back(session: Session, order: Order, rider: Rider, at: datetime) -> None:
    if order.status != S.FAILED or order.parcel_return != R.WITH_RIDER:
        box(session).text(rider.phone, f"Thanks: the office already has {order.code}.")
        return
    link = shifts.check_in_link(_check_in(session, order, rider, "parcel_return", at))
    box(session).text(
        rider.phone,
        f"📍 At the office with {order.code}? Open this link and tap *Allow*, then give the parcel to the "
        f"office:\n{link}",
    )


def after_failure(session: Session, order: Order, rider: Rider) -> None:
    """What the rider is told once a delivery has failed: bring it back, then say so."""
    box(session).buttons(
        rider.phone,
        f"📦 Please bring the parcel for {order.code} back to the office. When you're there, tap *Parcel at office*.",
        [(f"ret:{order.id}", "Parcel at office")],
    )


def record(session: Session, ci: CheckIn, rider: Rider, now: datetime) -> None:
    """The check-in page sent the phone's position for an arrival or a parcel brought back."""
    order = _lock(session, session.get(Order, ci.order_id))
    accuracy = f", accurate to about {round(ci.accuracy_m)} m" if ci.accuracy_m is not None else ""
    if ci.purpose == "arrival":
        if order.drop_lat is not None and order.drop_lng is not None:
            ci.distance_m = round(eta.distance_km(ci.lat, ci.lng, order.drop_lat, order.drop_lng) * 1000)
        far = _far(ci.distance_m, ci.accuracy_m)
        _event(session, order, EventKind.ARRIVED, Actor.RIDER, rider.id, now, check_in_id=ci.id,
               distance_m=ci.distance_m, accuracy_m=round(ci.accuracy_m) if ci.accuracy_m is not None else None,
               far=far)  # fmt: skip
        _alert(session, "arrival_far" if far else "rider_arrived", order, rider, now,
               distance_m=ci.distance_m, customer=order.customer_name)  # fmt: skip
        if order.status == S.PICKED_UP:
            box(session).buttons(
                rider.phone,
                f"📍 Arrival recorded at {shifts.local_time(now)}{accuracy}. Hand over the parcel and type "
                f"{order.customer_name}'s code, or tap *Couldn't deliver*.",
                [(f"dl:{order.id}", "Delivered"), (f"fl:{order.id}", "Couldn't deliver")],
            )
        return
    # parcel_return
    ci.distance_m = shifts.office_distance_m(ci.lat, ci.lng)
    far = _far(ci.distance_m, ci.accuracy_m)
    if order.parcel_return == R.WITH_RIDER:
        order.parcel_return = R.DROPPED_OFF
        _event(session, order, EventKind.PARCEL_RETURN, Actor.RIDER, rider.id, now, step=R.DROPPED_OFF,
               check_in_id=ci.id, distance_m=ci.distance_m, far=far)  # fmt: skip
        _alert(session, "parcel_back_far" if far else "parcel_back", order, rider, now, distance_m=ci.distance_m)
    box(session).text(
        rider.phone,
        f"📦 Thanks: {order.code} recorded at the office at {shifts.local_time(now)}. Hand it to the office; "
        "they'll confirm they have it.",
    )


# --- The office ---------------------------------------------------------------------------------


def _merchant(session: Session, order: Order) -> Merchant:
    return session.get(Merchant, order.merchant_id)


def _step(session: Session, order: Order, action: str, admin: str, at: datetime) -> Order:
    order = _lock(session, order)
    if order.status != S.FAILED or action not in NEXT_STEPS.get(order.parcel_return or "", ()):
        raise ParcelError(f"{order.code} is {STEP_LABELS.get(order.parcel_return, 'not on its way back')}: "
                          "that step doesn't fit now")  # fmt: skip
    return order


def office_step(session: Session, order: Order, action: str, admin: str, at: datetime) -> str:
    """received | shop_collects | we_return | back_with_shop. Returns what to show the admin.
    (redeliver is a reschedule: orders.transition to READY, done by the caller.)"""
    order = _step(session, order, action, admin, at)
    shop = _merchant(session, order)
    step = {"received": R.RECEIVED, "shop_collects": R.SHOP_COLLECTS, "we_return": R.WE_RETURN,
            "back_with_shop": R.BACK_WITH_SHOP}[action]  # fmt: skip
    order.parcel_return = step
    order.updated_at = at
    _event(session, order, EventKind.PARCEL_RETURN, Actor.ADMIN, admin, at, step=step)
    whose = f"{order.code} for {order.customer_name}"
    if step == R.SHOP_COLLECTS:
        settings = get_settings()
        pin = settings.office_pin
        where = f"the Menions office, {settings.company_address}" + (f"\n{maps_link(*pin)}" if pin else "")
        box(session).text(shop.phone, f"📦 Your parcel {whose} wasn't delivered. It's waiting for you at {where}.\n\n"
                                      "Please collect it, and show this message.")  # fmt: skip
        return f"{order.code}: {shop.shop_name} was told to collect it."
    if step == R.WE_RETURN:
        box(session).text(shop.phone, f"📦 Your parcel {whose} wasn't delivered. We're bringing it back to "
                                      f"{shop.shop_name}.")  # fmt: skip
        return f"{order.code}: {shop.shop_name} was told we're bringing it back."
    if step == R.BACK_WITH_SHOP:
        box(session).text(shop.phone, f"📦 Your parcel {whose} is back with you. Thank you.", optional=True)
        return f"{order.code} is back with {shop.shop_name}."
    return f"{order.code} is at the office."


def review_failure(session: Session, order: Order, admin: str, give_back: bool, note: str, at: datetime) -> str:
    """The office's decision on a failed delivery: give the drop back, or keep it used (with a
    reason the shop is told). Once per failure. Returns what to show the admin."""
    note = " ".join((note or "").split())[:300]
    order = _lock(session, order)
    if order.status != S.FAILED:
        raise ParcelError(f"{order.code} isn't a failed delivery now")
    if order.failure_review is not None:
        raise ParcelError(f"{order.code} was already reviewed")
    if not give_back and not note:
        raise ParcelError("give a reason: the shop is told it")
    shop = session.execute(
        select(Merchant).where(Merchant.id == order.merchant_id).with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()  # fmt: skip
    whose = f"{order.code} for {order.customer_name}"
    if give_back:
        before = (shop.drops_left or 0, shop.bonus_drops_left or 0)
        held = order.drop_used
        plans.return_drop(shop, order, at)
        back = (shop.drops_left or 0, shop.bonus_drops_left or 0) != before
        order.failure_review = FailureReview.DROP_RETURNED
        _event(session, order, EventKind.FAILURE_REVIEW, Actor.ADMIN, admin, at, decision="drop_returned",
               drop_returned=back, note=note or None)  # fmt: skip
        if back:
            text = f"✅ We've reviewed the failed delivery {whose}: your drop is back on your plan."
            reply = f"{order.code}: drop given back to {shop.shop_name}."
        elif held:
            text = (f"We've reviewed the failed delivery {whose} and would give your drop back, but the plan it came "
                    "from has ended, so it expired with it.")  # fmt: skip
            reply = f"{order.code}: the plan that drop came from has ended, so it couldn't go back."
        else:
            text, reply = "", f"{order.code}: it held no drop, so there was nothing to give back."
        if note and text:
            text += f"\n{note}"
        if text:
            box(session).text(shop.phone, text)
        return reply
    order.failure_review = FailureReview.DROP_KEPT
    _event(session, order, EventKind.FAILURE_REVIEW, Actor.ADMIN, admin, at, decision="drop_kept", note=note)
    box(session).text(shop.phone, f"We've reviewed the failed delivery {whose}. The drop stays used: {note}")
    return f"{order.code}: drop kept used; {shop.shop_name} was told why."


# --- The worker's watch ---------------------------------------------------------------------------


def watch(session: Session, now: datetime) -> None:
    """Failed parcels still with the rider after RETURN_OVERDUE: flagged on the dashboard, again
    every hour of the working day; the rider is reminded the first time."""
    settings, day = get_settings(), kampala_date(now)
    working = shifts.at_hour(day, settings.shift_day_start_hour) <= now < shifts.at_hour(
        day, settings.shift_day_end_hour
    )
    from app.jobs import since  # jobs imports bots that import this module

    waiting = session.execute(
        select(Order).where(Order.status == S.FAILED, Order.parcel_return == R.WITH_RIDER).order_by(Order.id)
    ).scalars()
    for order in waiting:
        failed_at = since(session, order)
        if now - failed_at < RETURN_OVERDUE:
            continue
        last = session.execute(
            select(func.max(AdminAlert.at)).where(
                AdminAlert.kind == "parcel_not_back", AdminAlert.order_id == order.id, AdminAlert.at >= failed_at
            )
        ).scalar()
        if last is not None and (not working or now - last < REPEAT_AFTER):
            continue
        rider = session.get(Rider, order.rider_id) if order.rider_id else None
        minutes = int((now - failed_at).total_seconds() // 60)
        _alert(session, "parcel_not_back", order, rider, now, minutes=minutes)
        if last is None and rider is not None:
            box(session).buttons(
                rider.phone,
                f"📦 {order.code} still isn't back at the office. Please bring it in now and tap *Parcel at office*. "
                f"Questions? Call the office.",
                [(f"ret:{order.id}", "Parcel at office")],
                optional=True,
            )


def failure_summary(session: Session, order: Order) -> str:
    """One line for the office's failed-delivery message: where the rider checked in."""
    ci = orders.arrival(session, order)
    if ci is None:
        return "No arrival check-in (marked by the office)."
    where = f"https://maps.google.com/?q={ci.lat},{ci.lng}"
    if _far(ci.distance_m, ci.accuracy_m):
        return f"⚠️ The rider checked in {distance_text(ci.distance_m)} from the customer's pin: {where}"
    return f"The rider checked in {distance_text(ci.distance_m)} from the customer's pin."
