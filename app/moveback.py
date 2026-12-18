"""Moving back from the Kapso sandbox to the real WhatsApp number.

While Meta's business verification was pending, clients used the shared sandbox number. Once
Railway is back on the real number, `/moveback DAYS confirm` gives every plan that ran during
the sandbox period DAYS extra days and tells every merchant and rider to use the real number.
It runs once: a second run would add the days again.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import plans
from app.bots.common import box, when
from app.models import AppSetting, Merchant, MerchantStatus, PlanRequest, Rider

DONE_KEY = "moveback_done"
MAX_DAYS = 60
CLIENT_STATUSES = (MerchantStatus.ACTIVE, MerchantStatus.PENDING)

MOVED = (
    "Menions is now on our official WhatsApp number: this one. Please save it as *Menions* and use it "
    "from now on. The test number we used before no longer answers."
)


@dataclass(frozen=True)
class Summary:
    merchants: int
    extended: int
    riders: int


def already_done(session: Session) -> AppSetting | None:
    return session.get(AppSetting, DONE_KEY)


def _ran_during_sandbox(merchant: Merchant, now: datetime, days: int) -> bool:
    """A plan with an end date that was running at some point in the last `days` days."""
    return (
        merchant.plan is not None
        and merchant.plan_ends is not None
        and not plans.never_ends(merchant.plan_ends)
        and merchant.plan_ends > now - timedelta(days=days)
    )


def _merchants(session: Session) -> list[Merchant]:
    query = select(Merchant).where(Merchant.status.in_(CLIENT_STATUSES)).order_by(Merchant.id)
    return list(session.execute(query).scalars())


def _riders(session: Session) -> list[Rider]:
    return list(session.execute(select(Rider).where(Rider.active.is_(True)).order_by(Rider.id)).scalars())


def preview(session: Session, now: datetime, days: int) -> Summary:
    merchants = _merchants(session)
    extended = sum(_ran_during_sandbox(m, now, days) for m in merchants)
    return Summary(len(merchants), extended, len(_riders(session)))


def _merchant_text(merchant: Merchant, old_end: datetime | None, days: int) -> str:
    if merchant.plan is None or merchant.plan_ends is None:
        return f"{MOVED} Send *hi* to choose a plan and start booking deliveries."
    plan = plans.get_plan(merchant.plan)
    drops = merchant.drops_left or 0
    if old_end is not None:
        return (
            f"{MOVED} Thank you for your patience during the test period: we've added *{days} extra days* "
            f"to your *{plan.name}* plan. It now runs until {when(merchant.plan_ends)} instead of "
            f"{when(old_end)}, with {drops} drops left. Send *menu* to book a delivery."
        )
    if plans.never_ends(merchant.plan_ends):
        return f"{MOVED} Your *{plan.name}* has no expiry: you have {drops} drops left. Send *menu* to book a delivery."
    return f"{MOVED} Your *{plan.name}* plan ended on {when(merchant.plan_ends)}. Send *hi* to renew."


def run(session: Session, now: datetime, days: int, admin: str) -> Summary:
    """Extend the plans, queue the messages, and record that it was done."""
    merchants = _merchants(session)
    extended = 0
    for merchant in merchants:
        old_end = None
        if _ran_during_sandbox(merchant, now, days):
            old_end = merchant.plan_ends
            merchant.plan_ends = old_end + timedelta(days=days)
            extended += 1
            if merchant.queued_request_id is not None:  # the renewal waiting for this plan's end
                request = session.get(PlanRequest, merchant.queued_request_id)
                if request is not None and request.starts_at == old_end:
                    request.starts_at = merchant.plan_ends
        box(session).text(merchant.phone, _merchant_text(merchant, old_end, days))
    riders = _riders(session)
    for rider in riders:
        box(session).text(rider.phone, f"{MOVED} Your shift messages and job offers come here from now on.")
    session.add(AppSetting(key=DONE_KEY, value=f"{now.isoformat()} {days} days by {admin}"))
    session.flush()
    return Summary(len(merchants), extended, len(riders))
