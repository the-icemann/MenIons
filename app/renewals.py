"""Plan renewals: starting queued renewals, and reminding merchants to renew.

Every 30 seconds (app/worker.py), for each active merchant:
  - a renewal paid early starts once the current plan ends or its drops run out (plans.roll_over);
  - on the morning of each thank-you drop day, while some remain: how many can be used today;
  - otherwise, once per plan period each: a reminder when drops run low, one when the plan is
    about to end, and one when it has ended. None while a renewal is already waiting.

Thresholds (REMINDERS): Daily on the last drop / 2 hours before the end; Weekly at 3 drops /
1 day before; Monthly at 10 drops / 3 days before; the No-Expiry Bundle at 20 drops (it never
ends); the free trial once both drops are used / 1 day before (it can't be renewed: choose a plan, and a first
Weekly, Monthly or Bundle plan bought in time comes with extra drops: plans.trial_extra_offer).
The reminders are courtesy messages: outside WhatsApp's 24-hour window they need an
approved template (app/messaging.py), else they're skipped quietly.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app import plans
from app.bots.common import when
from app.clock import KAMPALA
from app.messaging import outbox
from app.models import Merchant, MerchantStatus, PlanNotice
from app.whatsapp import templates

# plan period -> (remind at this many drops left or fewer, remind this long before the end)
REMINDERS: dict[str, tuple[int, timedelta]] = {
    "day": (1, timedelta(hours=2)),
    "week": (3, timedelta(days=1)),
    "month": (10, timedelta(days=3)),
    "none": (20, timedelta(0)),  # the bundle never ends: only the low-drops reminder
    "trial": (0, timedelta(days=1)),
}
# Thank-you drop reminders go out from this hour (Kampala) on each bonus day.
BONUS_MORNING_HOUR = 7
# "Your plan ended" goes only to plans that ended this recently (not to long-lapsed shops).
ENDED_NOTICE_WITHIN = timedelta(days=7)


def _first_time(session: Session, merchant: Merchant, kind: str, now: datetime) -> bool:
    """Record that this reminder goes out for this plan period. False if it already did."""
    inserted = session.execute(
        insert(PlanNotice)
        .values(merchant_id=merchant.id, kind=kind, plan_starts=merchant.plan_starts, at=now)
        .on_conflict_do_nothing(index_elements=["merchant_id", "kind", "plan_starts"])
        .returning(PlanNotice.id)
    ).scalar()
    return inserted is not None


def _renew_buttons(plan: plans.Plan) -> list[tuple[str, str]]:
    if plan.key == plans.TRIAL:
        return [("m:buy", "Choose a plan")]
    return [(f"plan:{plan.key}", "Renew now"), ("m:buy", "Other plans")]


def _renew_note(plan: plans.Plan, merchant: Merchant, now: datetime) -> str:
    if plan.key == plans.TRIAL:
        offer = plans.trial_extra_offer(merchant, now)
        return "\n\nChoose a plan now to keep booking deliveries after your free trial." + (
            f"\n{offer}" if offer else ""
        )
    if not plan.expires:
        return f"\n\nBuy your next {plan.name} now and it starts the moment these run out, so you never miss a booking."
    return (
        f"\n\nRenew now and your next {plan.name} starts when this one ends (or when you run out of drops), "
        "so you don't lose anything."
    )


def remind(session: Session, merchant: Merchant, now: datetime) -> None:
    plan = plans.get_plan(merchant.plan)
    low, before_end = REMINDERS[plan.period]
    left = merchant.drops_left or 0
    phone = outbox(session)
    if plans.plan_active(merchant, now):
        if left <= low and _first_time(session, merchant, "low_drops", now):
            head = (
                f"You've used all {plan.drops} free drops of your *free trial*."
                if left == 0 and plan.key == plans.TRIAL
                else f"You've used all {plan.drops} drops on your *{plan.name}* plan."
                if left == 0
                else f"Only *{left} drop{'s' if left != 1 else ''}* left on your *{plan.name}* plan "
                f"({plans.until(merchant.plan_ends)})."
            )
            note = (
                "\n\nRenew now to keep booking."
                if left == 0 and plan.key != plans.TRIAL
                else _renew_note(plan, merchant, now)
            )
            phone.buttons(merchant.phone, f"⏳ {head}{note}", _renew_buttons(plan), optional=True).use_template(
                templates.PLAN_BALANCE, plan.name, left, plans.until(merchant.plan_ends)
            )
        elif merchant.plan_ends - now <= before_end and _first_time(session, merchant, "ending", now):
            phone.buttons(
                merchant.phone,
                f"⏳ Your *{plan.name}* plan ends on {when(merchant.plan_ends)}, with {left} drop"
                f"{'s' if left != 1 else ''} left.{_renew_note(plan, merchant, now)}",
                _renew_buttons(plan),
                optional=True,
            ).use_template(
                templates.PLAN_BALANCE, plan.name, left, plans.until(merchant.plan_ends)
            )
        return
    if now - merchant.plan_ends <= ENDED_NOTICE_WITHIN and _first_time(session, merchant, "ended", now):
        text = f"Your *{plan.name}* plan ended on {when(merchant.plan_ends)}. Renew to keep booking deliveries."
        if plan.key == plans.TRIAL:
            text = f"Your *free trial* ended on {when(merchant.plan_ends)}. Choose a plan to keep booking deliveries."
            offer = plans.trial_extra_offer(merchant, now)
            if offer:
                text += f"\n\n{offer}"
        bonus = plans.thank_you_drops(left, plan.key) if plan.monthly else 0
        if bonus and now <= merchant.plan_ends + plans.RENEWAL_GRACE:
            text += (
                f"\n\n🎁 Renew Monthly by {when(merchant.plan_ends + plans.RENEWAL_GRACE)} and {bonus} of your unused "
                "drops come back free on the Tuesday, Thursday and Friday of your new month's first week."
            )
        phone.buttons(merchant.phone, text, _renew_buttons(plan), optional=True).use_template(
            templates.PLAN_ENDED, plan.name, when(merchant.plan_ends)
        )


def remind_thank_you_drops(session: Session, merchant: Merchant, now: datetime) -> None:
    """On the morning of each bonus day, while thank-you drops remain: how many can be used
    today, and the next day after it (or that today is the last)."""
    local = now.astimezone(KAMPALA)
    if not merchant.bonus_drops_left or local.hour < BONUS_MORNING_HOUR or merchant.plan_starts is None:
        return
    dates = plans.bonus_dates(merchant.plan_starts)
    if local.date() not in dates or local.date() == merchant.plan_starts.astimezone(KAMPALA).date():
        return  # not a bonus day, or the renewal message itself told them about today
    usable = plans.bonus_usable_now(merchant, now)
    index = dates.index(local.date())
    if usable <= 0 or not _first_time(session, merchant, f"bonus_day{index + 1}", now):
        return
    given = merchant.bonus_drops_given or 0
    opened_today = plans.giveback_schedule(given)[index]
    carried = usable - opened_today
    extra = f" (including {carried} carried over)" if carried > 0 else ""
    if index + 1 < len(dates):
        tail = f"Any you don't use carry to {dates[index + 1]:%a %d %b}."
        head = f"🎁 Today you can use *{usable} free thank-you drop{'s' if usable != 1 else ''}*{extra}."
    else:
        tail = "They expire tonight."
        head = f"🎁 Last day: *{usable} free thank-you drop{'s' if usable != 1 else ''}*{extra} to use today."
    outbox(session).buttons(merchant.phone, f"{head} {tail}", [("m:book", "Book a delivery")], optional=True)


def watch(session: Session, now: datetime) -> None:
    merchants = session.execute(
        select(Merchant)
        .where(Merchant.status == MerchantStatus.ACTIVE, Merchant.plan.is_not(None), Merchant.plan_ends.is_not(None))
        .order_by(Merchant.id)
        .with_for_update(skip_locked=True)
    ).scalars()
    for merchant in merchants:
        started = plans.roll_over(session, merchant, now)
        if started is not None:
            outbox(session).text(merchant.phone, "🔄 " + plans.start_message(started), optional=True)
            continue
        remind_thank_you_drops(session, merchant, now)
        if merchant.queued_request_id is not None:
            continue  # already renewed
        remind(session, merchant, now)
    session.flush()
