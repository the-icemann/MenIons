"""Plan catalogue, drop accounting and plan purchase requests."""

from __future__ import annotations

import calendar
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import KAMPALA, utcnow
from app.models import (
    PLAN_KEYS,
    FiscalDocument,
    Merchant,
    MerchantStatus,
    Order,
    PlanRequest,
    PlanRequestStatus,
    Receipt,
    plan_request_ref_seq,
)


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    price_ugx: int
    drops: int
    period: str  # "day" | "week" | "month" | "none" (the bundle: used until the drops run out) | "trial"

    @property
    def expires(self) -> bool:
        return self.period != "none"

    @property
    def monthly(self) -> bool:
        return self.period == "month"


CATALOGUE: dict[str, Plan] = {
    p.key: p
    for p in (
        # December 2026 prices. Each step down the list costs less per drop.
        Plan("daily_bronze", "Daily Bronze", 7_000, 3, "day"),  # 2,333 a drop
        Plan("daily_silver", "Daily Silver", 9_000, 5, "day"),  # 1,800
        Plan("daily_gold", "Daily Gold", 11_000, 7, "day"),  # 1,571
        Plan("weekly_bronze", "Weekly Bronze", 32_000, 22, "week"),  # 1,455
        Plan("weekly_silver", "Weekly Silver", 35_000, 25, "week"),  # 1,400
        Plan("weekly_gold", "Weekly Gold", 38_000, 28, "week"),  # 1,357
        Plan("monthly_bronze", "Monthly Bronze", 94_000, 72, "month"),  # 1,306
        Plan("monthly_silver", "Monthly Silver", 104_000, 82, "month"),  # 1,268
        Plan("monthly_gold", "Monthly Gold", 114_000, 92, "month"),  # 1,239
        Plan("bundle", "No-Expiry Bundle", 350_000, 300, "none"),  # 1,167, never expires
        # Free, never sold: a new shop takes it instead of paying, once (start_trial).
        Plan("trial", "Free Trial", 0, 2, "trial"),
    )
}
TRIAL = "trial"
TRIAL_DAYS = 5
# After the trial: the first Weekly, Monthly or Bundle plan bought within TRIAL_EXTRA_DAYS of the
# trial's end (or during it) comes with TRIAL_EXTRA_DROPS more drops (trial_extra_due).
TRIAL_EXTRA_DROPS = 3
TRIAL_EXTRA_DAYS = 7
TRIAL_EXTRA_PERIODS = ("week", "month", "none")
# What a shop can pay for: everything but the trial.
PAID_PLANS = tuple(key for key in CATALOGUE if key != TRIAL)
assert tuple(CATALOGUE) == PLAN_KEYS, "plans.CATALOGUE and models.PLAN_KEYS must list the same plans"

# One step above the stated volume, to steer merchants up. Change it here only.
# Old plan keys still on buttons in merchants' chats (renewal reminders), and what they buy now.
RENAMED = {"monthly": "monthly_bronze"}

RECOMMENDED_PLAN = {"1-2": "weekly_bronze", "3-5": "weekly_gold", "6+": "monthly_gold"}

PRIORITY_RIDER_PLANS = frozenset({"weekly_gold", "monthly_bronze", "monthly_silver", "monthly_gold", "bundle"})

# The bundle's plan_ends: far enough away to mean "never", so every date check still works.
NEVER = datetime(2999, 12, 31, tzinfo=UTC)


def never_ends(ends: datetime | None) -> bool:
    return ends is not None and ends >= NEVER


def until(ends: datetime | None) -> str:
    """'until Fri 18 Dec 14:00', or 'with no expiry' for the bundle."""
    from app.bots.common import when  # bots import this module

    return "with no expiry" if never_ends(ends) else f"until {when(ends)}"


class PlanError(Exception):
    pass


def get_plan(plan_key: str) -> Plan:
    try:
        return CATALOGUE[plan_key]
    except KeyError:
        raise PlanError(f"unknown plan: {plan_key!r}") from None


def plan_end(plan: Plan, at: datetime) -> datetime:
    """When a plan bought at `at` stops (exclusive)."""
    if not plan.expires:
        return NEVER
    local = at.astimezone(KAMPALA)
    if plan.period == "day":
        # A full 24 hours from purchase, not midnight: drops left unused in the evening can
        # still be booked first thing the next morning. Nobody loses drops overnight.
        end = local + timedelta(hours=24)
    elif plan.period == "week":
        end = local + timedelta(days=7)
    elif plan.period == "trial":
        end = local + timedelta(days=TRIAL_DAYS)
    else:
        # One calendar month: same day and time next month, clamped to the month's last day
        # (bought 31 Jan -> ends 28 or 29 Feb).
        year, month = (local.year + 1, 1) if local.month == 12 else (local.year, local.month + 1)
        day = min(local.day, calendar.monthrange(year, month)[1])
        end = local.replace(year=year, month=month, day=day)
    return end.astimezone(UTC)


# --- Thank-you drops (the give-back) ---------------------------------------------------------
# When a Monthly plan (any tier) is renewed as Monthly (any tier) (early, or within RENEWAL_GRACE of it ending), part
# of the old month's unused drops come back free on the Tuesday, Thursday and Friday of the new
# month's first week. Unused drops never carry over any other way, and thank-you drops never
# roll over again.
#
# The amount: with U unused drops, R(U) = GIVEBACK_MAX * (1 - e^(-U / GIVEBACK_TAU)), rounded
# down. It solves dR/dU = (GIVEBACK_MAX - R) / GIVEBACK_TAU, R(0) = 0: each extra unused drop earns
# less than the one before, R(U) <= U always, and it never reaches GIVEBACK_MAX. U is capped at
# the old plan's drops: the most anyone gets is 22 (Monthly Bronze), 23 (Silver) or 25 (Gold).
#
# The first 7 days of the new plan (Kampala calendar days, from the day it starts) always hold
# exactly one of each BONUS_WEEKDAYS. The give-back opens on those days in order, front-loaded,
# at most GIVEBACK_DAILY_CAP a day (giveback_schedule). Drops not used on their day carry to the
# next bonus day, and all expire at the end of the last one. On a bonus day they are used before
# the paid drops.

GIVEBACK_MAX = 32  # the ceiling the curve approaches (never reached)
GIVEBACK_TAU = 60  # how fast the give-back saturates: bigger is stingier
GIVEBACK_DAILY_CAP = 11
GIVEBACK_WEEK_DAYS = 7  # the bonus days fall in this many days from the new plan's start
BONUS_WEEKDAYS = (1, 3, 4)  # Tuesday, Thursday, Friday (Monday = 0)
RENEWAL_GRACE = timedelta(days=3)


def thank_you_drops(unused: int, plan_key: str = "monthly_gold") -> int:
    """How many of last month's unused drops come back, free, on renewing Monthly. plan_key is
    the plan that ended: unused drops can't exceed what it held."""
    unused = max(0, min(int(unused), CATALOGUE[plan_key].drops))
    return math.floor(GIVEBACK_MAX * (1 - math.exp(-unused / GIVEBACK_TAU)))


def giveback_schedule(bonus: int) -> list[int]:
    """How many of `bonus` drops open up on each bonus day: front-loaded, capped a day."""
    days = len(BONUS_WEEKDAYS)
    plan, remaining = [], bonus
    for day in range(days):
        today = min(GIVEBACK_DAILY_CAP, math.ceil(remaining / (days - day)))
        plan.append(today)
        remaining -= today
    return plan


def bonus_dates(start: datetime) -> list[date]:
    """The Tuesday, Thursday and Friday in the first week of a plan starting at `start`, in order."""
    first = start.astimezone(KAMPALA).date()
    week = (first + timedelta(days=i) for i in range(GIVEBACK_WEEK_DAYS))
    return [d for d in week if d.weekday() in BONUS_WEEKDAYS]


def _midnight_after(day: date) -> datetime:
    return datetime.combine(day + timedelta(days=1), time.min, tzinfo=KAMPALA).astimezone(UTC)


def bonus_usable_now(merchant: Merchant, at: datetime) -> int:
    """How many thank-you drops can be used right now: on a bonus day, what has opened up so
    far (carrying over earlier bonus days), less what has been used. Otherwise none."""
    left = merchant.bonus_drops_left or 0
    if left <= 0 or merchant.plan_starts is None or merchant.bonus_drops_until is None:
        return 0
    if not merchant.plan_starts <= at < merchant.bonus_drops_until:
        return 0
    dates = bonus_dates(merchant.plan_starts)
    today = at.astimezone(KAMPALA).date()
    if today not in dates:
        return 0
    given = merchant.bonus_drops_given or 0
    opened = sum(giveback_schedule(given)[: dates.index(today) + 1])
    return max(0, min(left, opened - (given - left)))


def next_bonus_day(merchant: Merchant, at: datetime) -> date | None:
    """The next bonus day (today counts) while thank-you drops remain."""
    if not merchant.bonus_drops_left or merchant.plan_starts is None or merchant.bonus_drops_until is None:
        return None
    today = at.astimezone(KAMPALA).date()
    return next((d for d in bonus_dates(merchant.plan_starts) if d >= today and at < merchant.bonus_drops_until), None)


def giveback_text(bonus: int, start: datetime) -> str:
    days = ", ".join(f"{d:%a %d %b}: {n}" for d, n in zip(bonus_dates(start), giveback_schedule(bonus), strict=True))
    return (
        f"{bonus} of last month's unused drops are yours free on the Tuesday, Thursday and Friday of your new "
        f"month's first week ({days}). Any you don't use carry to the next of those days, then expire."
    )


def bonus_available(merchant: Merchant, at: datetime) -> bool:
    """Can a thank-you drop be used now?"""
    return bonus_usable_now(merchant, at) > 0


# --- Starting plans --------------------------------------------------------------------------


def activate_plan(merchant: Merchant, plan_key: str, at: datetime) -> None:
    """Start a plan now. It replaces any current plan; unused drops (and thank-you drops) expire."""
    plan = get_plan(plan_key)
    merchant.plan = plan.key
    merchant.plan_starts = at
    merchant.plan_ends = plan_end(plan, at)
    merchant.drops_left = plan.drops
    merchant.bonus_drops_left, merchant.bonus_drops_given, merchant.bonus_drops_until = 0, 0, None
    if plan.key == TRIAL:
        merchant.trial_ends = merchant.plan_ends  # kept: the next plan overwrites plan_ends


def can_take_trial(merchant: Merchant) -> bool:
    """A new shop, not yet approved, that hasn't taken the trial or paid for a plan."""
    return (
        merchant.status == MerchantStatus.PENDING
        and merchant.trial_at is None
        and merchant.held_request_id is None
        and merchant.plan is None
    )


def start_trial(merchant: Merchant, at: datetime) -> PlanStart:
    """The shop passed review on the free trial: its free drops start now."""
    activate_plan(merchant, TRIAL, at)
    return PlanStart(get_plan(TRIAL), False, at, merchant.plan_ends, 0)


def plan_active(merchant: Merchant, at: datetime) -> bool:
    return (
        merchant.plan is not None
        and merchant.plan_starts is not None
        and merchant.plan_ends is not None
        and merchant.plan_starts <= at < merchant.plan_ends
    )


@dataclass(frozen=True)
class PlanStart:
    """What a payment (or a rollover) did to the merchant's plan."""

    plan: Plan
    queued: bool  # True: it starts when the current plan ends
    starts: datetime
    ends: datetime
    bonus: int  # thank-you drops given
    trial_extra: int = 0  # extra drops for a first plan bought after the free trial


def trial_extra_deadline(merchant: Merchant) -> datetime | None:
    """Until when a shop that took the free trial gets the extra drops with a first Weekly,
    Monthly or Bundle plan, whatever it bought in between (a Daily plan doesn't use the offer).
    None if it never took the trial or has had the extra drops already."""
    if merchant.trial_ends is None or merchant.trial_extra_at is not None:
        return None
    return merchant.trial_ends + timedelta(days=TRIAL_EXTRA_DAYS)


def trial_extra_due(merchant: Merchant, plan: Plan, at: datetime) -> int:
    """The extra drops a plan starting now comes with: TRIAL_EXTRA_DROPS for a shop that took
    the free trial, buying its first Weekly, Monthly or Bundle plan by the deadline."""
    deadline = trial_extra_deadline(merchant)
    if deadline is None or plan.period not in TRIAL_EXTRA_PERIODS or at > deadline:
        return 0
    return TRIAL_EXTRA_DROPS


def trial_extra_offer(merchant: Merchant, at: datetime) -> str:
    """The offer, for messages to a shop on the free trial: empty once it has lapsed."""
    from app.bots.common import when  # bots import this module

    deadline = trial_extra_deadline(merchant)
    if deadline is None or at > deadline:
        return ""
    return (
        f"🎁 Choose a Weekly, Monthly or the No-Expiry Bundle plan by {when(deadline)} and get "
        f"{TRIAL_EXTRA_DROPS} extra drops on top of it."
    )


def _renew_monthly(merchant: Merchant, new_plan: str) -> bool:
    return merchant.plan in CATALOGUE and get_plan(merchant.plan).monthly and get_plan(new_plan).monthly


def _start(merchant: Merchant, plan_key: str, start: datetime, *, thank_you: bool) -> PlanStart:
    unused = merchant.drops_left or 0
    bonus = thank_you_drops(unused, merchant.plan) if thank_you and _renew_monthly(merchant, plan_key) else 0
    activate_plan(merchant, plan_key, start)
    if bonus:
        merchant.bonus_drops_left = merchant.bonus_drops_given = bonus
        merchant.bonus_drops_until = _midnight_after(bonus_dates(start)[-1])
    return PlanStart(get_plan(plan_key), False, start, merchant.plan_ends, bonus)


def start_or_queue(merchant: Merchant, request: PlanRequest, at: datetime) -> PlanStart:
    """The plan a payment bought. Renewing the same plan while it's still running, with drops
    left, queues the new one to start when the current one ends or its drops run out (nothing
    is lost, nothing carries over). Anything else starts now and replaces the current plan."""
    plan = get_plan(request.plan)
    if (
        plan_active(merchant, at) and merchant.plan == plan.key and merchant.queued_request_id is None
        and (merchant.drops_left or 0) > 0
    ):  # fmt: skip
        merchant.queued_request_id = request.id
        request.starts_at = merchant.plan_ends
        return PlanStart(plan, True, merchant.plan_ends, plan_end(plan, merchant.plan_ends), 0)
    lapsed_in_grace = (
        not plan_active(merchant, at)
        and merchant.plan_ends is not None
        and merchant.plan_ends <= at <= merchant.plan_ends + RENEWAL_GRACE
    )
    request.starts_at = at
    extra = trial_extra_due(merchant, plan, at)
    start = _start(merchant, plan.key, at, thank_you=lapsed_in_grace)
    if extra:
        merchant.drops_left = (merchant.drops_left or 0) + extra
        merchant.trial_extra_at = at
        start = PlanStart(start.plan, False, start.starts, start.ends, start.bonus, extra)
    return start


def start_message(start: PlanStart) -> str:
    """What the merchant is told about the plan they just paid for (or that just began)."""
    from app.bots.common import when  # bots import this module

    if start.queued:
        if never_ends(start.starts):
            return (
                f"Your next *{start.plan.name}* ({start.plan.drops} drops) starts when you use up your current "
                "drops. Nothing is lost."
            )
        return (
            f"Your next *{start.plan.name}* plan ({start.plan.drops} drops) starts when the current one ends on "
            f"{when(start.starts)}, or sooner if you use up your current drops. Nothing is lost."
        )
    if start.plan.key == TRIAL:
        return (
            f"Your *free trial* has started: {start.plan.drops} free drops {until(start.ends)}. "
            f"Then choose a plan from the menu (*Buy or renew plan*): a Weekly, Monthly or the No-Expiry Bundle "
            f"plan comes with {TRIAL_EXTRA_DROPS} extra drops if you buy it within {TRIAL_EXTRA_DAYS} days of "
            "your trial ending."
        )
    if start.trial_extra:
        return (
            f"Your *{start.plan.name}* plan is active: {start.plan.drops} drops + {start.trial_extra} extra "
            f"for trying Menions = {start.plan.drops + start.trial_extra} drops {until(start.ends)}."
        )
    text = f"Your *{start.plan.name}* plan is active: {start.plan.drops} drops {until(start.ends)}."
    if start.bonus:
        text += f"\n\n🎁 Thank you for renewing! {giveback_text(start.bonus, start.starts)}"
    return text


def roll_over(session: Session, merchant: Merchant, now: datetime) -> PlanStart | None:
    """Start the queued renewal once the current plan has ended, or as soon as its drops run
    out (nobody waits days with no drops). After an end, the new period runs on from the old
    end, so a late check loses the merchant nothing; after running out, it starts now."""
    if merchant.queued_request_id is None or merchant.plan_ends is None:
        return None
    ran_out = (merchant.drops_left or 0) <= 0
    if now < merchant.plan_ends and not ran_out:
        return None
    request = session.get(PlanRequest, merchant.queued_request_id)
    merchant.queued_request_id = None
    if request is None or request.status != PlanRequestStatus.APPROVED:
        return None  # refunded while it waited
    start = merchant.plan_ends if now >= merchant.plan_ends else now
    request.starts_at = start
    return _start(merchant, request.plan, start, thank_you=True)


def drop_refusal(merchant: Merchant, at: datetime) -> str | None:
    """Why this merchant can't use a drop right now, or None if they can."""
    if bonus_available(merchant, at):
        return None
    if merchant.plan is None or merchant.plan_starts is None or merchant.plan_ends is None:
        return "no_plan"
    if not (merchant.plan_starts <= at < merchant.plan_ends):
        return "plan_expired"
    if not merchant.drops_left or merchant.drops_left <= 0:
        return "no_drops_left"
    return None


def has_drop(merchant: Merchant, at: datetime) -> bool:
    return drop_refusal(merchant, at) is None


def use_drop(merchant: Merchant, order: Order, at: datetime | None = None) -> bool:
    """Take one drop for this order: a thank-you drop if one is open now, else a plan drop.
    Called only by the order state machine, with the merchant row locked. Does nothing if the
    order already holds a drop."""
    if order.drop_used:
        return False
    at = at or order.created_at
    if at is not None and bonus_available(merchant, at):
        merchant.bonus_drops_left -= 1
        order.drop_kind = "bonus"
    elif merchant.drops_left and merchant.drops_left > 0:
        merchant.drops_left -= 1
        order.drop_kind = "plan"
    else:
        raise PlanError("no drops left")
    order.drop_used = True
    return True


def return_drop(merchant: Merchant, order: Order, at: datetime) -> bool:
    """Give this order's drop back. Called only by the order state machine, with the
    merchant row locked. Does nothing if the order holds no drop.

    The drop goes back only to the plan it came from: if that plan has ended or been
    replaced since the booking, the drop expired with it. Returns True if drops_left grew.
    """
    if not order.drop_used:
        return False
    kind = order.drop_kind or "plan"
    order.drop_used, order.drop_kind = False, None
    if kind == "bonus":
        same_bonus = (
            merchant.bonus_drops_until is not None
            and at < merchant.bonus_drops_until
            and merchant.plan_starts is not None
            and merchant.plan_starts <= order.created_at
        )
        if same_bonus:
            merchant.bonus_drops_left = (merchant.bonus_drops_left or 0) + 1
        return False  # drops_left didn't grow
    same_plan = (
        merchant.plan is not None
        and merchant.plan_starts is not None
        and merchant.plan_ends is not None
        and merchant.plan_starts <= order.created_at
        and at < merchant.plan_ends
    )
    if same_plan:
        merchant.drops_left = (merchant.drops_left or 0) + 1
    return same_plan


def recommend_plan(expected_daily_drops: str) -> str:
    try:
        return RECOMMENDED_PLAN[expected_daily_drops]
    except KeyError:
        raise PlanError(f"unknown volume: {expected_daily_drops!r}") from None


def priority_riders(merchant: Merchant) -> list[int]:
    if merchant.plan in PRIORITY_RIDER_PLANS:
        return list(merchant.priority_rider_ids or [])
    return []


# --- Plan purchase requests ---------------------------------------------------------


def _momo_reference(session: Session, merchant: Merchant) -> str:
    """e.g. MNI-KISEME-014: what the merchant types as the MoMo payment reason."""
    slug = re.sub(r"[^A-Z0-9]", "", merchant.shop_name.upper())[:6] or "SHOP"
    number = session.execute(select(plan_request_ref_seq.next_value())).scalar_one()
    return f"MNI-{slug}-{number:03d}"


def create_plan_request(session: Session, merchant: Merchant, plan_key: str, at: datetime | None = None) -> PlanRequest:
    plan = get_plan(plan_key)
    if plan.key not in PAID_PLANS:
        raise PlanError(f"{plan.name} can't be bought")
    request = PlanRequest(
        merchant_id=merchant.id,
        plan=plan.key,
        amount_ugx=plan.price_ugx,
        momo_reference=_momo_reference(session, merchant),
        status=PlanRequestStatus.AWAITING_PAYMENT,
        created_at=at or utcnow(),
    )
    session.add(request)
    session.flush()
    return request


def _lock_request(session: Session, request: PlanRequest) -> PlanRequest:
    session.flush()
    return session.execute(
        select(PlanRequest)
        .where(PlanRequest.id == request.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()


def claim_payment(session: Session, request: PlanRequest, at: datetime | None = None) -> None:
    """The merchant says they have paid. Safe to call twice."""
    request = _lock_request(session, request)
    if request.status == PlanRequestStatus.PAYMENT_CLAIMED:
        return
    if request.status != PlanRequestStatus.AWAITING_PAYMENT:
        raise PlanError(f"request is {request.status}; payment can't be claimed")
    request.status = PlanRequestStatus.PAYMENT_CLAIMED
    request.paid_claimed_at = at or utcnow()
    session.flush()


@dataclass(frozen=True)
class Approval:
    """What approving a plan request produced. `receipt` exists only once the FDN is known."""

    request: PlanRequest
    fiscal: FiscalDocument
    receipt: Receipt | None
    start: PlanStart | None  # None while held: a new shop's plan starts when it passes review
    held: bool = False  # a new shop paid; the plan waits for an admin to approve the shop


def approve_plan_request(
    session: Session,
    request: PlanRequest,
    approved_by: str,
    at: datetime | None = None,
    *,
    efris_fdn: str | None = None,
    efris_verification_code: str | None = None,
) -> Approval | None:
    """The money is in. In one transaction: the request becomes APPROVED, the plan starts and
    a FiscalDocument records that URA's e-receipt is owed.

    A new shop (PENDING) is reviewed first: its plan is held (merchant.held_request_id) and
    starts when an admin approves the shop (merchants.approve), or is refunded if turned down.

    approved_by is an admin's phone, or "pawapay:<deposit id>" for an automatic payment.
    With the FDN and verification code, the e-receipt is recorded and the plan_purchase
    receipt is issued at once; without them, the receipt follows when the FDN arrives
    (billing.record_fdn). URA allows 24 hours for that.

    Returns None if the request was already approved (nothing changes then).
    """
    from app import billing

    at = at or utcnow()
    efris_fdn = (efris_fdn or "").strip()
    efris_verification_code = (efris_verification_code or "").strip()
    if bool(efris_fdn) != bool(efris_verification_code):
        raise PlanError("give both the EFRIS FDN and the verification code, or neither")
    with session.begin_nested():
        request = _lock_request(session, request)
        if request.status == PlanRequestStatus.APPROVED:
            return None
        if request.status not in (PlanRequestStatus.PAYMENT_CLAIMED, PlanRequestStatus.AWAITING_PAYMENT):
            raise PlanError(f"request is {request.status}; it can't be approved")

        merchant = session.execute(
            select(Merchant)
            .where(Merchant.id == request.merchant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).scalar_one()

        if merchant.status == MerchantStatus.PENDING and merchant.held_request_id is not None:
            raise PlanError("this shop already paid and is waiting for review")
        request.status = PlanRequestStatus.APPROVED
        request.approved_by = str(approved_by)
        request.approved_at = at
        held = merchant.status == MerchantStatus.PENDING
        if held:
            merchant.held_request_id = request.id
            start = None
        else:
            start = start_or_queue(merchant, request, at)
        session.flush()

        fiscal = billing.open_invoice(session, request, at)
        receipt = None
        if efris_fdn:
            receipt = billing.record_fdn(session, fiscal, efris_fdn, efris_verification_code, str(approved_by), at)
        return Approval(request, fiscal, receipt, start, held)


def reject_plan_request(session: Session, request: PlanRequest, admin_id: str, at: datetime | None = None) -> None:
    request = _lock_request(session, request)
    if request.status == PlanRequestStatus.REJECTED:
        return
    if request.status == PlanRequestStatus.APPROVED:
        raise PlanError("request is already approved; void the receipt instead")
    request.status = PlanRequestStatus.REJECTED
    request.approved_by = str(admin_id)
    request.approved_at = at or utcnow()
    session.flush()
