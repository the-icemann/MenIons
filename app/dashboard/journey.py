"""Where someone who signed up on menions.com has got to: from the website form, through the
WhatsApp registration or rider application, to a live shop or a working rider.

Everything is matched by phone number: the sign-up, the shop (merchants.phone), the rider
application and the rider (phone), and the WhatsApp conversation, whose step says where in the
bot's questions someone stopped if they haven't finished.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    ApplicationStatus,
    Conversation,
    Merchant,
    MerchantStatus,
    Order,
    OrderStatus,
    PlanRequest,
    PlanRequestStatus,
    Rider,
    RiderApplication,
    Shift,
    Signup,
    SignupStatus,
)

# The bot's questions, by the conversation step they wait on (the longest matching prefix wins).
STEPS = {
    "onb:welcome": "the welcome and privacy notice",
    "onb:shop": "the shop's name",
    "onb:owner": "the owner's name",
    "onb:sells": "what the shop sells",
    "onb:volume": "deliveries a day",
    "onb:pin": "the pickup location",
    "onb:landmark": "the pickup landmark",
    "onb:samples": "product photos",
    "onb:id_": "the owner's or representative's ID",
    "onb:confirm": "confirming the shop's details",
    "id:": "the owner's or representative's ID",
    "plan:choose": "choosing a plan",
    "plan:": "paying for the plan",
    "tin:": "the TIN",
    "app:agree": "the privacy notice",
    "app:name": "their name",
    "app:nin": "their National ID number",
    "app:permit": "their driving permit number",
    "app:photo": "the document photos",
    "app:plate": "the number plate",
    "app:home": "where they live",
    "app:g_": "the guarantor's details",
}


def step_label(step: str | None) -> str | None:
    if not step:
        return None
    found = [prefix for prefix in STEPS if step.startswith(prefix)]
    return STEPS[max(found, key=len)] if found else None


@dataclass
class Milestone:
    label: str
    at: datetime | None = None  # when it happened; None and done=True: done, time not kept
    done: bool = False
    detail: str = ""
    href: str = ""


@dataclass
class Journey:
    signup: Signup
    stage: str  # a few words: where they are now
    tone: str  # ok, warn, bad or "" (nothing yet)
    milestones: list[Milestone] = field(default_factory=list)
    stopped_at: str | None = None  # the bot's question they haven't answered, if registering
    last_message_at: datetime | None = None
    conversation: Conversation | None = None
    merchant: Merchant | None = None
    rider: Rider | None = None
    application: RiderApplication | None = None


def journey(session: Session, signup: Signup) -> Journey:
    phone = signup.phone
    conversation = session.get(Conversation, phone)
    stopped = step_label(conversation.step) if conversation else None
    j = Journey(
        signup,
        "",
        "",
        conversation=conversation,
        stopped_at=stopped,
        last_message_at=conversation.last_inbound_at if conversation else None,
    )
    j.milestones.append(Milestone("Signed up on menions.com", signup.created_at, True))
    activated = signup.activated_at or (conversation.last_inbound_at if conversation else None)
    j.milestones.append(
        Milestone(
            "Wrote to the bot on WhatsApp",
            signup.activated_at,
            bool(activated),
            "" if activated else "Hasn't written yet",
        )
    )
    if signup.kind == "shop":
        _shop(session, j)
    else:
        _rider(session, j)
    if signup.status == SignupStatus.DISMISSED and not (j.merchant or j.rider or j.application):
        j.stage, j.tone = "dismissed", ""
    return j


def _shop(session: Session, j: Journey) -> None:
    m = session.execute(select(Merchant).where(Merchant.phone == j.signup.phone)).scalar()
    j.merchant = m
    registering = bool(j.stopped_at) and (j.conversation.step or "").startswith("onb:")
    href = f"/admin/merchants/{m.id}" if m else ""
    j.milestones.append(
        Milestone(
            "Registered the shop",
            m.created_at if m else None,
            m is not None,
            m.shop_name if m else (f"Stopped at {j.stopped_at}" if registering else ""),
            href,
        )
    )
    if m is None:
        if registering:
            j.stage, j.tone = f"registering · at {j.stopped_at}", "warn"
        elif j.milestones[1].done:
            j.stage, j.tone = "wrote to the bot, not registered", "warn"
        else:
            j.stage, j.tone = "not on WhatsApp yet", ""
        # The rest of the way, greyed, so it's plain how far is left.
        for label in ("Sent product photos", "Gave the ID of the person behind it", "Chose a plan", "Paid",
                      "Approved by us"):  # fmt: skip
            j.milestones.append(Milestone(label))
        return
    photos = len(m.sample_photos or [])
    j.milestones.append(
        Milestone("Sent product photos", None, photos > 0, f"{photos} photo{'s' if photos != 1 else ''}")
    )
    j.milestones.append(
        Milestone(
            "Gave the ID of the person behind it",
            m.id_given_at,
            m.id_number is not None,
            f"{m.id_name or m.owner_name} ({m.id_role})" if m.id_number else "Not yet",
        )
    )
    requests = list(
        session.execute(select(PlanRequest).where(PlanRequest.merchant_id == m.id).order_by(PlanRequest.id)).scalars()
    )
    first = requests[0] if requests else None
    chose = m.trial_at or (first.created_at if first else None)
    j.milestones.append(
        Milestone(
            "Chose a plan",
            chose,
            bool(chose),
            "Free trial" if m.trial_at else (first.plan.replace("_", " ").title() if first else "Not yet"),
        )
    )
    paid = next((r for r in requests if r.status == PlanRequestStatus.APPROVED), None)
    claimed = next((r for r in requests if r.status == PlanRequestStatus.PAYMENT_CLAIMED), None)
    j.milestones.append(
        Milestone(
            "Paid",
            paid.approved_at if paid else None,
            paid is not None or bool(m.trial_at),
            "Free trial: nothing to pay"
            if m.trial_at and not paid
            else ("Payment claimed, waiting for us to confirm" if claimed else ("" if paid else "Not yet")),
        )
    )
    j.milestones.append(
        Milestone(
            "Approved by us",
            m.reviewed_at,
            m.status == MerchantStatus.ACTIVE,
            f"by {m.reviewed_by}" if m.reviewed_by else "",
        )
    )
    if m.status == MerchantStatus.ACTIVE:
        j.stage, j.tone = "shop is live", "ok"
    elif m.status in (MerchantStatus.REJECTED, MerchantStatus.SUSPENDED):
        j.stage, j.tone = {"REJECTED": "turned down", "SUSPENDED": "suspended"}[m.status], "bad"
    elif claimed:
        j.stage, j.tone = "payment to confirm", "bad"
    elif m.held_request_id or m.trial_at:
        j.stage, j.tone = "waiting for review", "warn"
    elif j.stopped_at:
        j.stage, j.tone = f"registered · at {j.stopped_at}", "warn"
    else:
        j.stage, j.tone = "registered · no plan chosen", "warn"


def _rider(session: Session, j: Journey) -> None:
    phone = j.signup.phone
    app = session.execute(
        select(RiderApplication).where(RiderApplication.phone == phone).order_by(RiderApplication.id.desc()).limit(1)
    ).scalar()
    rider = session.execute(select(Rider).where(Rider.phone == phone)).scalar()
    j.application, j.rider = app, rider
    applying = bool(j.stopped_at) and (j.conversation.step or "").startswith("app:")
    j.milestones.append(
        Milestone(
            "Sent the rider application",
            app.submitted_at if app else None,
            app is not None,
            f"Stopped at {j.stopped_at}" if applying and app is None else "",
            f"/admin/applications/{app.id}" if app else "",
        )
    )
    decided = app is not None and app.status != ApplicationStatus.SUBMITTED
    j.milestones.append(
        Milestone(
            "Approved by us" if not app or app.status != ApplicationStatus.REJECTED else "Turned down",
            app.decided_at if decided else None,
            bool(app and app.status == ApplicationStatus.APPROVED) or rider is not None,
            (f"by {app.decided_by}" if decided and app.decided_by else "")
            + (f": {app.reason}" if decided and app.reason else ""),
        )
    )
    href = f"/admin/riders/{rider.id}" if rider else ""
    j.milestones.append(
        Milestone(
            "Rostered on a bike",
            None,
            bool(rider and rider.bike_id),
            "" if rider and rider.bike_id else "Not yet",
            href,
        )
    )
    first_shift = (
        session.execute(select(func.min(Shift.started_at)).where(Shift.rider_id == rider.id)).scalar()
        if rider
        else None
    )
    j.milestones.append(
        Milestone("First shift", first_shift, first_shift is not None, "" if first_shift else "Not yet")
    )
    delivered = (
        session.execute(
            select(func.count(Order.id)).where(Order.rider_id == rider.id, Order.status == OrderStatus.DELIVERED)
        ).scalar_one()
        if rider
        else 0
    )
    j.milestones.append(Milestone("Deliveries made", None, delivered > 0, str(delivered), href))
    if rider is not None:
        if not rider.active:
            j.stage, j.tone = "rider removed", "bad"
        elif delivered or first_shift:
            j.stage, j.tone = "rider · working", "ok"
        else:
            j.stage, j.tone = "rider · not started", "ok"
    elif app is not None:
        j.stage, j.tone = {
            "SUBMITTED": ("application waiting", "warn"),
            "REJECTED": ("turned down", "bad"),
            "APPROVED": ("approved", "ok"),
        }[app.status]
    elif applying:
        j.stage, j.tone = f"applying · at {j.stopped_at}", "warn"
    elif j.milestones[1].done:
        j.stage, j.tone = "wrote to the bot, no application", "warn"
    else:
        j.stage, j.tone = "not on WhatsApp yet", ""
