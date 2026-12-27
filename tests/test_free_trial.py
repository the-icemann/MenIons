"""The free trial: a new shop takes 2 drops for 5 days instead of paying, once, after review."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app import merchants, orders, plans, renewals
from app.config import get_settings
from app.models import (
    FailureReview,
    FiscalDocument,
    MerchantStatus,
    OrderStatus,
    PlanRequest,
    PlanRequestStatus,
    Receipt,
    ReceiptType,
    Refund,
)
from tests.conftest import T0, advance, arrive, book, make_merchant, make_rider
from tests.test_billing import new_shop, run
from tests.test_bots import ADMIN, body, buttons, pick, say, tap


def _ids(out, who):
    return [b[0] if isinstance(b, tuple) else b["id"] for b in buttons(out, who)]


def test_a_new_shop_is_offered_the_trial_next_to_the_plans(session):
    merchant = new_shop(session)
    out = say(session, merchant.phone, "hi")
    assert "Try Menions free" in body(out, merchant.phone)
    assert "trial:start" in _ids(out, merchant.phone)


def test_taking_the_trial_waits_for_review_then_starts_2_drops_for_5_days(session):
    merchant = new_shop(session)
    say(session, merchant.phone, "hi")
    out = tap(session, merchant.phone, "trial:start")
    assert merchant.trial_at is not None and merchant.plan is None
    assert "free deliveries start the moment" in body(out, merchant.phone)
    assert "Free trial" in body(out, ADMIN)
    assert merchants.awaiting_review(session) == [merchant]
    assert merchants.on_trial_review(merchant)

    out = say(session, merchant.phone, "hi")  # still waiting: no plans, no second offer
    assert "We're checking" in body(out, merchant.phone) and "trial:start" not in _ids(out, merchant.phone)

    later = T0 + timedelta(hours=3)
    start, out = run(session, merchants.approve, merchant, "boss", later)
    assert merchant.status == MerchantStatus.ACTIVE and merchant.plan == plans.TRIAL
    assert merchant.drops_left == 2 and merchant.plan_starts == later
    assert merchant.plan_ends == later + timedelta(days=5)
    assert "free trial* has started" in body(out, merchant.phone)
    # The shop-approved template says "the plan you paid for": not used for a trial.
    assert not [m for m in out if m.phone == merchant.phone and m.template]
    # Nothing was sold: no payment, invoice or receipt.
    assert session.query(PlanRequest).count() == 0
    assert session.query(FiscalDocument).count() == 0 and session.query(Receipt).count() == 0
    assert merchants.awaiting_review(session) == []


def test_turning_down_a_trial_shop_refunds_nothing(session):
    merchant = new_shop(session)
    tap(session, merchant.phone, "trial:start")
    refund, out = run(session, merchants.reject, merchant, "boss", "photos don't match what you sell", T0)
    assert refund is None and merchant.status == MerchantStatus.REJECTED
    assert "can't take on" in body(out, merchant.phone) and "payment" not in body(out, merchant.phone)
    assert session.query(Refund).count() == 0


def test_the_trial_is_once_per_shop_and_cannot_be_bought(session):
    merchant = new_shop(session)
    tap(session, merchant.phone, "trial:start")
    first = merchant.trial_at
    tap(session, merchant.phone, "trial:start")
    assert merchant.trial_at == first
    run(session, merchants.approve, merchant, "boss", T0)

    # An approved shop (on or after its trial) is never offered it again.
    assert not plans.can_take_trial(merchant)
    out = tap(session, merchant.phone, "m:buy")
    assert "trial:start" not in _ids(out, merchant.phone) and "Try Menions free" not in body(out, merchant.phone)
    # Nor can it be bought, by button or directly.
    pick(session, merchant.phone, "plan:trial")
    assert session.query(PlanRequest).count() == 0
    with pytest.raises(plans.PlanError):
        plans.create_plan_request(session, merchant, plans.TRIAL, T0)


def test_a_shop_that_already_paid_is_not_given_the_trial(session):
    merchant = new_shop(session)
    say(session, merchant.phone, "hi")
    pick(session, merchant.phone, "plan:weekly_gold")
    request = session.execute(select(PlanRequest)).scalar_one()
    tap(session, merchant.phone, f"paid:{request.id}")
    out = tap(session, merchant.phone, "trial:start")
    assert merchant.trial_at is None and "already paid" in body(out, merchant.phone)


def test_taking_the_trial_cancels_an_unpaid_plan_choice(session):
    merchant = new_shop(session)
    say(session, merchant.phone, "hi")
    pick(session, merchant.phone, "plan:weekly_gold")
    tap(session, merchant.phone, "trial:start")
    request = session.execute(select(PlanRequest)).scalar_one()
    assert request.status == PlanRequestStatus.REJECTED and request.approved_by == "superseded"


def test_buying_a_plan_during_the_trial_starts_it_now_with_3_extra_drops(session):
    merchant = make_merchant(session, plan=plans.TRIAL, at=T0)
    request = plans.create_plan_request(session, merchant, "weekly_gold", T0 + timedelta(days=1))
    approval = plans.approve_plan_request(session, request, "admin", T0 + timedelta(days=1))
    assert not approval.start.queued and merchant.plan == "weekly_gold"
    assert approval.start.trial_extra == 3 and merchant.drops_left == 28 + 3
    assert "28 drops + 3 extra" in plans.start_message(approval.start)


def test_a_daily_plan_after_the_trial_has_no_extra_drops(session):
    merchant = make_merchant(session, plan=plans.TRIAL, at=T0)
    request = plans.create_plan_request(session, merchant, "daily_gold", T0 + timedelta(days=1))
    approval = plans.approve_plan_request(session, request, "admin", T0 + timedelta(days=1))
    assert approval.start.trial_extra == 0 and merchant.drops_left == 7


@pytest.mark.parametrize(("days_after_end", "extra"), [(3, 3), (8, 0)])
def test_a_daily_plan_first_keeps_the_offer_for_a_weekly_one(session, days_after_end, extra):
    merchant = make_merchant(session, plan=plans.TRIAL, at=T0)
    trial_ends = merchant.plan_ends
    daily = plans.create_plan_request(session, merchant, "daily_gold", trial_ends + timedelta(days=1))
    assert plans.approve_plan_request(session, daily, "admin", trial_ends + timedelta(days=1)).start.trial_extra == 0
    assert merchant.trial_ends == trial_ends and merchant.trial_extra_at is None  # the trial's end is kept
    at = trial_ends + timedelta(days=days_after_end)
    weekly = plans.create_plan_request(session, merchant, "weekly_gold", at)
    approval = plans.approve_plan_request(session, weekly, "admin", at)
    assert approval.start.trial_extra == extra and merchant.drops_left == 28 + extra
    assert merchant.trial_extra_at == (at if extra else None)


def test_a_shop_that_never_took_the_trial_gets_no_extra_drops(session):
    merchant = make_merchant(session, plan="daily_gold", at=T0)
    assert merchant.trial_ends is None
    request = plans.create_plan_request(session, merchant, "weekly_gold", T0 + timedelta(hours=1))
    assert plans.approve_plan_request(session, request, "admin", T0 + timedelta(hours=1)).start.trial_extra == 0


@pytest.mark.parametrize(("days_after_end", "extra"), [(6, 3), (8, 0)])
def test_the_extra_drops_last_7_days_after_the_trial_ends(session, days_after_end, extra):
    merchant = make_merchant(session, plan=plans.TRIAL, at=T0)
    at = merchant.plan_ends + timedelta(days=days_after_end)
    request = plans.create_plan_request(session, merchant, "monthly_bronze", at)
    approval = plans.approve_plan_request(session, request, "admin", at)
    assert approval.start.trial_extra == extra and merchant.drops_left == 72 + extra
    # Once only: the next plan is an ordinary one.
    again = plans.create_plan_request(session, merchant, "weekly_gold", at + timedelta(days=40))
    assert plans.approve_plan_request(session, again, "admin", at + timedelta(days=40)).start.trial_extra == 0


def test_trial_reminders_point_to_paid_plans_with_the_offer(session):
    merchant = make_merchant(session, plan=plans.TRIAL, at=T0)
    assert merchant.drops_left == 2
    merchant.drops_left = 1  # one free drop used: no nagging yet
    _, out = run(session, renewals.remind, merchant, T0 + timedelta(hours=1))
    assert not [m for m in out if m.phone == merchant.phone]

    merchant.drops_left = 0  # both used: urge a plan, with the extra drops
    _, out = run(session, renewals.remind, merchant, T0 + timedelta(hours=2))
    text = body(out, merchant.phone)
    assert "used all 2 free drops" in text and "3 extra drops" in text and "Weekly, Monthly" in text
    assert _ids(out, merchant.phone) == ["m:buy"]

    _, out = run(session, renewals.remind, merchant, T0 + timedelta(days=5, hours=1))
    text = body(out, merchant.phone)
    assert "free trial* ended" in text and "3 extra drops" in text and _ids(out, merchant.phone) == ["m:buy"]


def test_a_failed_trial_delivery_gives_the_drop_back_at_once(session):
    merchant = make_merchant(session, plan=plans.TRIAL, at=T0)
    rider = make_rider(session)
    order = advance(session, book(session, merchant), rider, OrderStatus.PICKED_UP)
    assert merchant.drops_left == 1
    arrive(session, order, rider, at=T0 + timedelta(minutes=5))
    orders.transition(session, order, OrderStatus.FAILED, "rider", rider.id, {"reason": "unreachable"},
                      at=T0 + timedelta(minutes=6))  # fmt: skip
    assert merchant.drops_left == 2 and not order.drop_used
    assert order.failure_review == FailureReview.DROP_RETURNED  # nothing for the office to review
    notice = session.execute(
        select(Receipt).where(Receipt.type == ReceiptType.FAILED_DELIVERY_MERCHANT)
    ).scalar_one()  # fmt: skip
    assert "free trial delivery" in str(notice.snapshot)


def test_the_trial_invitation_mentions_the_extra_drops(session):
    merchant = new_shop(session)
    assert "3 extra drops" in body(say(session, merchant.phone, "hi"), merchant.phone)
    assert "3 extra drops" in body(tap(session, merchant.phone, "trial:start"), merchant.phone)


def test_choosing_a_weekly_plan_on_the_trial_shows_the_extra_drops(session):
    merchant = make_merchant(session, plan=plans.TRIAL, at=T0)
    text = body(pick(session, merchant.phone, "plan:weekly_gold"), merchant.phone)
    assert "3 extra drops for trying Menions: 31 drops in all" in text


def test_choosing_a_daily_plan_on_the_trial_points_to_the_extra_drops(session):
    merchant = make_merchant(session, plan=plans.TRIAL, at=T0)
    text = body(pick(session, merchant.phone, "plan:daily_gold"), merchant.phone)
    assert "would come with 3 extra drops" in text and "for trying Menions" not in text


def test_paying_by_pin_on_the_trial_says_the_free_drops_expire(session, monkeypatch):
    monkeypatch.setattr(get_settings(), "payments_provider", "pawapay")
    merchant = make_merchant(session, plan=plans.TRIAL, at=T0)
    text = body(pick(session, merchant.phone, "plan:monthly_bronze"), merchant.phone)
    assert "ends your free trial: its 2 unused free drops will expire" in text
    assert "3 extra drops for trying Menions: 75 drops in all" in text


def test_a_shop_that_never_took_the_trial_sees_no_offer(session):
    merchant = make_merchant(session, plan="daily_gold", at=T0)
    assert "extra drops" not in body(pick(session, merchant.phone, "plan:weekly_gold"), merchant.phone)
