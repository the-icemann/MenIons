from datetime import datetime, timedelta

import pytest

from app import merchants, plans
from app.clock import KAMPALA
from app.models import MerchantStatus, PlanRequest, PlanRequestStatus, Receipt
from tests.conftest import T0, make_merchant


def kampala(*args) -> datetime:
    return datetime(*args, tzinfo=KAMPALA)


def test_catalogue_matches_the_brief():
    got = {key: (p.price_ugx, p.drops, p.period) for key, p in plans.CATALOGUE.items()}
    assert got == {
        "daily_bronze": (7_000, 3, "day"),
        "daily_silver": (9_000, 5, "day"),
        "daily_gold": (11_000, 7, "day"),
        "weekly_bronze": (32_000, 22, "week"),
        "weekly_silver": (35_000, 25, "week"),
        "weekly_gold": (38_000, 28, "week"),
        "monthly_bronze": (94_000, 72, "month"),
        "monthly_silver": (104_000, 82, "month"),
        "monthly_gold": (114_000, 92, "month"),
        "bundle": (350_000, 300, "none"),
        "trial": (0, 2, "trial"),
    }
    # Each step down the list is cheaper per drop, apart from the bundle, which pays for never expiring.
    per_drop = [p.price_ugx / p.drops for p in plans.CATALOGUE.values() if p.expires and p.key in plans.PAID_PLANS]
    assert per_drop == sorted(per_drop, reverse=True)


def test_the_bundle_never_expires_and_is_used_until_its_drops_run_out(session):
    merchant = make_merchant(session, plan="bundle", at=T0)
    assert merchant.drops_left == 300 and plans.never_ends(merchant.plan_ends)
    assert plans.has_drop(merchant, T0 + timedelta(days=3650))
    merchant.drops_left = 0
    assert plans.drop_refusal(merchant, T0 + timedelta(days=400)) == "no_drops_left"
    assert plans.until(merchant.plan_ends) == "with no expiry"
    assert "with no expiry" in plans.start_message(plans.PlanStart(plans.get_plan("bundle"), False, T0, plans.NEVER, 0))


def test_daily_plan_lasts_24_hours_from_purchase(session):
    bought = kampala(2026, 11, 10, 8, 30)
    merchant = make_merchant(session, plan="daily_silver", at=bought)
    assert merchant.drops_left == 5
    assert merchant.plan_ends == kampala(2026, 11, 11, 8, 30)
    assert plans.has_drop(merchant, kampala(2026, 11, 11, 7, 0))  # first thing next morning
    assert not plans.has_drop(merchant, kampala(2026, 11, 11, 8, 30))
    assert plans.drop_refusal(merchant, kampala(2026, 11, 11, 8, 30)) == "plan_expired"


def test_a_daily_plan_bought_in_the_evening_keeps_its_drops_overnight(session):
    merchant = make_merchant(session, plan="daily_gold", at=kampala(2026, 11, 10, 18, 30))
    assert merchant.plan_ends == kampala(2026, 11, 11, 18, 30)
    assert plans.has_drop(merchant, kampala(2026, 11, 11, 9, 0))
    merchant = make_merchant(session, plan="daily_gold", at=kampala(2026, 11, 10, 23, 59))
    assert merchant.plan_ends == kampala(2026, 11, 11, 23, 59)


def test_weekly_is_seven_days_and_monthly_is_a_calendar_month():
    week = plans.plan_end(plans.get_plan("weekly_gold"), T0)
    assert week == T0 + timedelta(days=7)
    month = plans.get_plan("monthly_bronze")
    assert plans.plan_end(month, kampala(2026, 11, 10, 12, 0)) == kampala(2026, 12, 10, 12, 0)
    assert plans.plan_end(month, kampala(2026, 12, 15, 9, 0)) == kampala(2027, 1, 15, 9, 0)
    assert plans.plan_end(month, kampala(2027, 1, 31, 9, 0)) == kampala(2027, 2, 28, 9, 0)


def test_a_new_plan_replaces_the_old_one_and_unused_drops_expire(session):
    merchant = make_merchant(session, plan="weekly_gold")
    merchant.drops_left = 12
    plans.activate_plan(merchant, "daily_bronze", T0 + timedelta(days=1))
    assert (merchant.plan, merchant.drops_left) == ("daily_bronze", 3)


def test_has_drop_needs_a_plan_time_left_and_drops(session):
    assert plans.drop_refusal(make_merchant(session, plan=None), T0) == "no_plan"
    merchant = make_merchant(session, plan="weekly_bronze")
    assert plans.has_drop(merchant, T0)
    merchant.drops_left = 0
    assert plans.drop_refusal(merchant, T0) == "no_drops_left"


def test_recommend_plan_steers_one_step_up():
    assert plans.recommend_plan("1-2") == "weekly_bronze"
    assert plans.recommend_plan("3-5") == "weekly_gold"
    assert plans.recommend_plan("6+") == "monthly_gold"
    with pytest.raises(plans.PlanError):
        plans.recommend_plan("lots")


def test_priority_riders_only_on_weekly_gold_monthly_and_the_bundle(session):
    for plan, expected in [("weekly_gold", [4, 9]), ("monthly_bronze", [4, 9]), ("monthly_gold", [4, 9]),
                           ("bundle", [4, 9]), ("weekly_silver", []), ("daily_gold", []), (None, [])]:  # fmt: skip
        merchant = make_merchant(session, plan=plan, priority_rider_ids=[4, 9])
        assert plans.priority_riders(merchant) == expected


def test_plan_request_carries_the_catalogue_price_and_a_unique_reference(session):
    merchant = make_merchant(session, plan=None, status=MerchantStatus.PENDING, shop_name="Kisementi Threads")
    requests = [plans.create_plan_request(session, merchant, "weekly_gold", T0) for _ in range(5)]
    assert all(r.amount_ugx == 38_000 and r.status == PlanRequestStatus.AWAITING_PAYMENT for r in requests)
    references = [r.momo_reference for r in requests]
    assert len(set(references)) == 5
    assert all(ref.startswith("MNI-KISEME-") for ref in references)
    with pytest.raises(plans.PlanError):
        plans.create_plan_request(session, merchant, "platinum", T0)


def test_approve_activates_plan_and_merchant_once(session):
    merchant = make_merchant(session, plan=None, status=MerchantStatus.PENDING)
    request = plans.create_plan_request(session, merchant, "weekly_gold", T0)
    plans.claim_payment(session, request, T0)
    plans.claim_payment(session, request, T0 + timedelta(minutes=1))  # twice is harmless
    assert request.status == PlanRequestStatus.PAYMENT_CLAIMED and request.paid_claimed_at == T0

    approved_at = T0 + timedelta(minutes=5)
    approval = plans.approve_plan_request(
        session, request, "admin-1", approved_at, efris_fdn="FDN123", efris_verification_code="VC456"
    )
    assert approval.held and approval.start is None
    assert request.status == PlanRequestStatus.APPROVED and request.approved_by == "admin-1"
    # A new shop: the plan waits for the review, then starts when the shop is approved.
    assert merchant.status == MerchantStatus.PENDING and merchant.held_request_id == request.id
    assert merchant.plan is None
    reviewed_at = approved_at + timedelta(hours=2)
    merchants.approve(session, merchant, "boss", reviewed_at)
    assert merchant.status == MerchantStatus.ACTIVE and merchant.held_request_id is None
    assert (merchant.plan, merchant.drops_left, merchant.plan_starts) == ("weekly_gold", 28, reviewed_at)
    assert request.starts_at == reviewed_at and (merchant.reviewed_by, merchant.reviewed_at) == ("boss", reviewed_at)
    approved_at = reviewed_at
    receipt = approval.receipt
    assert receipt.type == "plan_purchase" and receipt.amount_ugx == 38_000
    assert (receipt.efris_fdn, receipt.efris_verification_code) == ("FDN123", "VC456")
    assert (approval.fiscal.status, approval.fiscal.fdn, approval.fiscal.receipt_id) == ("ISSUED", "FDN123", receipt.id)

    # Approving again changes nothing: no second receipt, no reset of used drops or dates.
    merchant.drops_left = 14
    again = plans.approve_plan_request(
        session, request, "admin-2", approved_at + timedelta(hours=3), efris_fdn="X", efris_verification_code="Y"
    )
    assert again is None
    assert (merchant.drops_left, merchant.plan_starts, request.approved_by) == (14, approved_at, "admin-1")
    assert session.query(Receipt).filter_by(plan_request_id=request.id).count() == 1


def test_admin_can_approve_before_the_merchant_claims(session):
    merchant = make_merchant(session, plan=None, status=MerchantStatus.PENDING)
    request = plans.create_plan_request(session, merchant, "daily_gold", T0)
    assert plans.approve_plan_request(session, request, "a", T0, efris_fdn="F", efris_verification_code="V")
    assert merchant.held_request_id == request.id


def test_approval_without_the_fdn_starts_the_plan_and_owes_efris(session):
    """URA allows 24 hours: the plan starts now, the receipt waits for the FDN."""
    merchant = make_merchant(session, plan=None, status=MerchantStatus.ACTIVE)  # reviewed before
    request = plans.create_plan_request(session, merchant, "weekly_gold", T0)
    approval = plans.approve_plan_request(session, request, "a", T0)
    assert merchant.status == MerchantStatus.ACTIVE and merchant.drops_left == 28
    assert approval.receipt is None
    assert (approval.fiscal.status, approval.fiscal.reference) == ("PENDING", request.momo_reference)
    assert session.query(Receipt).count() == 0


def test_half_the_efris_numbers_is_refused_and_changes_nothing(session):
    merchant = make_merchant(session, plan=None, status=MerchantStatus.PENDING)
    request = plans.create_plan_request(session, merchant, "weekly_gold", T0)
    for fdn, code in [("", "VC"), ("FDN", ""), ("FDN", "  ")]:
        with pytest.raises(plans.PlanError, match="EFRIS"):
            plans.approve_plan_request(session, request, "a", T0, efris_fdn=fdn, efris_verification_code=code)
    session.refresh(request)
    assert request.status == PlanRequestStatus.AWAITING_PAYMENT
    assert merchant.status == MerchantStatus.PENDING and merchant.plan is None
    assert session.query(Receipt).count() == 0


def test_approving_does_not_unsuspend_a_merchant(session):
    merchant = make_merchant(session, plan=None, status=MerchantStatus.SUSPENDED)
    request = plans.create_plan_request(session, merchant, "weekly_gold", T0)
    plans.approve_plan_request(session, request, "a", T0, efris_fdn="F", efris_verification_code="V")
    assert merchant.status == MerchantStatus.SUSPENDED


def test_reject_and_its_limits(session):
    merchant = make_merchant(session, plan=None, status=MerchantStatus.PENDING)
    request = plans.create_plan_request(session, merchant, "weekly_gold", T0)
    plans.reject_plan_request(session, request, "a", T0)
    assert request.status == PlanRequestStatus.REJECTED
    with pytest.raises(plans.PlanError):
        plans.approve_plan_request(session, request, "a", T0, efris_fdn="F", efris_verification_code="V")
    with pytest.raises(plans.PlanError):
        plans.claim_payment(session, request, T0)
    assert merchant.plan is None and session.get(PlanRequest, request.id).approved_by == "a"


def test_the_plan_menu_fits_whatsapps_list_limits(session):
    """WhatsApp refuses a list with more than 10 rows, or titles over 24 characters."""
    from app.bots import merchant as merchant_bot
    from app.messaging import take_outbox
    from app.models import Conversation

    merchant = make_merchant(session, plan=None, expected_daily_drops="6+")
    conversation = Conversation(phone=merchant.phone, role="merchant", context={})
    session.add(conversation)
    merchant_bot.show_plans(session, conversation, merchant)
    (sent,) = take_outbox(session)
    rows = [row for section in sent.sections for row in section["rows"]]
    assert len(rows) == len(plans.PAID_PLANS) <= 10  # the free trial is a button of its own, not a row
    assert all(len(r["title"]) <= 24 and len(r["description"]) <= 72 for r in rows)
    assert all(len(section["title"]) <= 24 for section in sent.sections)
    assert "Monthly Gold ⭐" in [r["title"] for r in rows]
    assert "UGX 350,000 · 300 drops · never expires" in [r["description"] for r in rows]
