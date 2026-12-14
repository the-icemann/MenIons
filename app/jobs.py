"""The worker's watch over jobs that aren't moving.

  - waiting for a rider (READY) longer than JOB_UNACCEPTED_MINUTES: offered again, office told
  - accepted but not collected (ASSIGNED) for JOB_PICKUP_MINUTES: rider asked, office told
  - collected but not delivered (PICKED_UP) for JOB_DELIVERY_MINUTES: the same

The office is told again every hour while nothing changes, during the working day. A job waiting
for a rider is only counted from the start of the working day: nobody is on shift at night. Each
alert is an admin_alerts row (kind "job_stuck"), which is also how we know it was sent.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.bots import effects
from app.bots.common import box, local_phone
from app.clock import kampala_date
from app.config import get_settings
from app.models import AdminAlert, EventKind, Merchant, Order, OrderEvent, OrderStatus, Rider
from app.shifts import at_hour, local_time

S = OrderStatus
REPEAT_AFTER = timedelta(hours=1)


def since(session: Session, order: Order) -> datetime:
    """When the order came to where it is now (also when it was last given to another rider)."""
    at = session.execute(
        select(func.max(OrderEvent.at)).where(
            OrderEvent.order_id == order.id, OrderEvent.kind == EventKind.TRANSITION
        )
    ).scalar()
    return at or order.updated_at


def watch(session: Session, now: datetime) -> None:
    settings, day = get_settings(), kampala_date(now)
    opening = at_hour(day, settings.shift_day_start_hour)
    working = opening <= now < at_hour(day, settings.shift_day_end_hour)
    limits = {
        S.READY: settings.job_unaccepted_minutes,
        S.ASSIGNED: settings.job_pickup_minutes,
        S.PICKED_UP: settings.job_delivery_minutes,
    }
    for order in session.execute(select(Order).where(Order.status.in_(limits)).order_by(Order.id)).scalars():
        status = S(order.status)
        if not limits[status] or (status == S.READY and not working):
            continue
        start = since(session, order)
        counted_from = max(start, opening) if status == S.READY else start
        if now - counted_from < timedelta(minutes=limits[status]):
            continue
        last = session.execute(
            select(func.max(AdminAlert.at)).where(
                AdminAlert.kind == "job_stuck", AdminAlert.order_id == order.id, AdminAlert.at >= start
            )
        ).scalar()
        if last is not None and (not working or now - last < REPEAT_AFTER):
            continue
        _alert(session, order, status, start, now, first=last is None)


def _alert(session: Session, order: Order, status: OrderStatus, start: datetime, now: datetime, *, first: bool) -> None:
    merchant = session.get(Merchant, order.merchant_id)
    rider = session.get(Rider, order.rider_id) if order.rider_id else None
    minutes = int((now - start).total_seconds() // 60)
    waited = f"{minutes} min" if minutes < 120 else f"{minutes // 60} hours"
    route = f"{order.code} ({merchant.shop_name} → {order.customer_name})"
    if status == S.READY:
        offered = effects.offer(session, order, merchant, now)
        again = f"We've offered it again to {len(offered)} rider(s)." if offered else "No rider can take it now."
        text = f"⏳ {route} has waited {waited} for a rider. {again}\nAssign: /assign {order.code} RIDER-PHONE"
    else:
        what = "hasn't collected" if status == S.ASSIGNED else "hasn't delivered"
        asked = "asked" if first else "asked earlier"
        text = (
            f"⏳ {rider.name} {what} {route}, {waited} after {'taking' if status == S.ASSIGNED else 'collecting'} it. "
            f"We've {asked} them. Call them: {local_phone(rider.phone)}.\n"
            f"Give it to someone else: /assign {order.code} RIDER-PHONE"
        )
        if first:
            question = (
                f"⏳ You took {order.code} at {local_time(start)}. Have you collected the parcel?"
                if status == S.ASSIGNED
                else f"⏳ How is {order.code} going? You've had it since {local_time(start)}. "
                "If something is wrong, call the office."
            )
            box(session).buttons(rider.phone, question, effects.job_buttons(order), optional=True)
    effects.notify_admins(session, text)
    session.add(
        AdminAlert(
            kind="job_stuck", order_id=order.id, rider_id=order.rider_id, at=now,
            data={"order_code": order.code, "status": str(status), "minutes": minutes},
        )
    )  # fmt: skip
    session.flush()
