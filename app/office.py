"""What the office is told, kept for the dashboard as well as sent on WhatsApp.

Each notice the bots and the worker send admins about a rider, a delivery or a shop is also an
admin_alerts row of its own kind, tied to that rider (rider_id), delivery (order_id) or shop
(data["merchant_id"]). So the dashboard shows the same thing as WhatsApp: in Needs tackling, on
the profile it concerns and next to it in the lists, until someone marks it handled.

NOTICES gives each kind its title and tone. Routine ones (news, not work: a bike handed back)
are recorded but never counted as something to tackle (app/dashboard/data.ROUTINE_ALERTS).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.clock import utcnow
from app.models import AdminAlert, Merchant, Order, Rider

# kind: (title, tone, routine)
NOTICES: dict[str, tuple[str, str, bool]] = {
    "bike_not_back": ("Bike not handed back", "warn", False),
    "bike_late_back": ("Bike late back: call the rider", "bad", False),
    "bike_missing": ("Bike missing", "bad", False),
    "bike_held_by_other": ("Bike still with the last rider", "warn", False),
    "bike_in_repair_rider_waiting": ("Rider waiting: bike out for repair", "warn", False),
    "bike_problem": ("Bike problem reported", "bad", False),
    "bike_unsafe": ("Bike not safe to ride", "bad", False),
    "no_show": ("No-show for a shift", "bad", False),
    "cant_come": ("Rider can't come", "warn", False),
    "not_working": ("Rider tapped Not working", "warn", False),
    "shift_no_rider": ("Shift without a rider", "warn", False),
    "location_missed": ("Location link not opened", "warn", False),
    "job_given_back": ("Job given back", "warn", False),
    "bike_handed_back": ("Bike handed back", "ok", True),
    "bike_safe_after_report": ("Rider carrying on after a report", "ok", True),
    "delivering_after_shift": ("Delivering after the shift", "ok", True),
}
ROUTINE = tuple(kind for kind, (_, _, routine) in NOTICES.items() if routine)


def record(
    session: Session,
    kind: str,
    text: str,
    *,
    rider: Rider | None = None,
    order: Order | None = None,
    merchant: Merchant | None = None,
    at: datetime | None = None,
) -> AdminAlert:
    assert kind in NOTICES, kind
    data: dict = {"text": text}
    if merchant is None and order is not None:
        data["merchant_id"] = order.merchant_id
    if merchant is not None:
        data["merchant_id"] = merchant.id
    if order is not None:
        data["order_code"] = order.code
    if rider is not None:
        data["rider"] = rider.name
    alert = AdminAlert(kind=kind, at=at or utcnow(), data=data, rider_id=rider.id if rider else None,
                       order_id=order.id if order else None)  # fmt: skip
    session.add(alert)
    return alert
