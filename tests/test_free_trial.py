"""The free trial: a new shop takes 5 drops for 5 days instead of paying, once, after review."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app import merchants, plans, renewals
from app.models import FiscalDocument, MerchantStatus, PlanRequest, PlanRequestStatus, Receipt, Refund
from tests.conftest import T0, make_merchant
from tests.test_billing import new_shop, run
from tests.test_bots import ADMIN, body, buttons, pick, say, tap


def _ids(out, who):
    return [b[0] if isinstance(b, tuple) else b["id"] for b in buttons(out, who)]


def test_a_new_shop_is_offered_the_trial_next_to_the_plans(session):
    merchant = new_shop(session)
    out = say(session, merchant.phone, "hi")
    assert "Try Menions free" in body(out, merchant.phone)
    assert "trial:start" in _ids(out, merchant.phone)


def test_taking_the_trial_waits_for_review_then_starts_5_drops_for_5_days(session):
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
    assert merchant.drops_left == 5 and merchant.plan_starts == later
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


def test_buying_a_plan_during_the_trial_starts_it_now_and_ends_the_trial(session):
    merchant = make_merchant(session, plan=plans.TRIAL, at=T0)
    request = plans.create_plan_request(session, merchant, "weekly_gold", T0 + timedelta(days=1))
    approval = plans.approve_plan_request(session, request, "admin", T0 + timedelta(days=1))
    assert not approval.start.queued and merchant.plan == "weekly_gold" and merchant.drops_left == 28


def test_trial_reminders_point_to_paid_plans(session):
    merchant = make_merchant(session, plan=plans.TRIAL, at=T0)
    merchant.drops_left = 1
    _, out = run(session, renewals.remind, merchant, T0 + timedelta(hours=1))
    assert "Choose a plan" in body(out, merchant.phone)
    assert _ids(out, merchant.phone) == ["m:buy"]

    _, out = run(session, renewals.remind, merchant, T0 + timedelta(days=5, hours=1))
    assert "free trial* ended" in body(out, merchant.phone) and _ids(out, merchant.phone) == ["m:buy"]
