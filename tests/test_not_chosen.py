"""A shop that registered but never chose a plan or the free trial: the office sees it, can start
its free trial for it, or turn it down."""

import pytest

from app import merchants, plans
from app.dashboard import notifications
from app.models import MerchantStatus, PlanRequest, PlanRequestStatus, Refund
from tests.conftest import T0
from tests.test_billing import new_shop, run
from tests.test_bots import body, pick, say
from tests.test_dashboard import EMAIL, csrf, signed_in, web  # noqa: F401


def _queue(session, key):
    return next(q for q in notifications.summary(session).queues if q.key == key)


def test_a_shop_that_hasnt_chosen_is_listed_and_counted(session):
    shop = new_shop(session)
    assert merchants.registered_not_chosen(session) == [shop]
    assert _queue(session, "unchosen").count == 1 and _queue(session, "shops").count == 0
    # Choosing the trial moves it to the review queue.
    shop.trial_at = T0
    session.flush()
    assert merchants.registered_not_chosen(session) == []
    assert _queue(session, "unchosen").count == 0 and _queue(session, "shops").count == 1


def test_a_claimed_payment_is_in_the_payments_queue_not_this_one(session):
    shop = new_shop(session)
    request = plans.create_plan_request(session, shop, "weekly_gold", T0)
    plans.claim_payment(session, request)
    assert merchants.registered_not_chosen(session) == []
    with pytest.raises(merchants.ReviewError, match="payment under way"):
        run(session, merchants.approve_on_trial, shop, "boss", T0)


def test_the_office_starts_the_free_trial(session):
    shop = new_shop(session)
    say(session, shop.phone, "hi")
    pick(session, shop.phone, "plan:weekly_gold")  # chose a plan, never paid
    start, out = run(session, merchants.approve_on_trial, shop, "boss", T0)
    assert start.plan.key == plans.TRIAL and shop.status == MerchantStatus.ACTIVE
    assert shop.trial_at == T0 and shop.drops_left == 2 and shop.reviewed_by == "boss"
    assert "approved" in body(out, shop.phone)
    # The unpaid choice can't be paid later on top of the trial.
    requests = session.query(PlanRequest).filter_by(merchant_id=shop.id).all()
    assert requests and all(r.status != PlanRequestStatus.AWAITING_PAYMENT for r in requests)
    with pytest.raises(merchants.ReviewError):  # once only
        run(session, merchants.approve_on_trial, shop, "boss", T0)


def test_turning_down_a_shop_that_hasnt_chosen_refunds_nothing(session):
    shop = new_shop(session)
    refund, out = run(session, merchants.reject, shop, "boss", "we don't deliver for this kind of shop", T0)
    assert refund is None and shop.status == MerchantStatus.REJECTED
    assert "can't take on" in body(out, shop.phone) and "payment" not in body(out, shop.phone)
    assert session.query(Refund).count() == 0


def test_the_dashboard_shows_it_and_starts_the_trial(web, session):  # noqa: F811
    signed_in(web, session)
    shop = new_shop(session)
    approvals = web.get("/admin/approvals").text
    assert "Registered, no plan chosen yet (1)" in approvals and f"/admin/merchants/{shop.id}" in approvals
    page = web.get(f"/admin/merchants/{shop.id}")
    assert "registered · no plan chosen" in page.text and "/approve-trial" in page.text
    assert web.post(f"/admin/merchants/{shop.id}/approve-trial", data={"csrf": "nope"}).status_code == 403
    done = web.post(f"/admin/merchants/{shop.id}/approve-trial", data={"csrf": csrf(page.text)})
    assert "Approved:" in done.text
    session.refresh(shop)
    assert shop.status == MerchantStatus.ACTIVE and shop.plan == plans.TRIAL and shop.reviewed_by == EMAIL
