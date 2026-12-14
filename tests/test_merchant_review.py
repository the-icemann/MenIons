# ruff: noqa: F811 - pytest fixtures imported from test_billing are used as arguments
"""A new shop pays, then an admin reviews it: approving starts the plan, turning it down refunds."""

from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app import billing, merchants, plans, privacy
from app.config import get_settings
from app.models import FiscalDocument, MerchantStatus, PlanRequestStatus, Refund
from tests.conftest import T0, make_merchant
from tests.test_billing import (  # noqa: F401 - fixtures used by name
    choose_and_pay,
    fake_provider,
    gateway,
    manual_efris,
    new_shop,
    only_deposit,
    run,
)
from tests.test_bots import ADMIN, body, say, tap


def _paid_by_pin(session, gateway):
    merchant = new_shop(session)
    request, _ = choose_and_pay(session, merchant)
    tap(session, merchant.phone, f"pay:{request.id}")
    deposit = only_deposit(session, request)
    gateway.complete(deposit.deposit_id)
    run(session, billing.check_deposit, deposit)
    return merchant, request, deposit


def test_a_held_shop_is_listed_and_cannot_pay_twice(session, gateway):
    merchant, request, _ = _paid_by_pin(session, gateway)
    assert merchants.awaiting_review(session) == [merchant]
    assert not merchants.paid_by_hand(session, merchant)
    other = plans.create_plan_request(session, merchant, "daily_gold", T0)
    with pytest.raises(plans.PlanError, match="waiting for review"):
        plans.approve_plan_request(session, other, "admin", T0)


def test_turning_a_shop_down_refunds_it_through_pawapay(session, gateway):
    merchant, request, deposit = _paid_by_pin(session, gateway)
    with pytest.raises(merchants.ReviewError, match="reason"):
        merchants.reject(session, merchant, "boss", "  ", T0)

    refund, out = run(session, merchants.reject, merchant, "boss", "photos don't match what you sell", T0)
    assert merchant.status == MerchantStatus.REJECTED and merchant.held_request_id is None
    assert merchant.review_note == "photos don't match what you sell" and merchant.reviewed_by == "boss"
    assert "can't take on" in body(out, merchant.phone) and "turned down" in body(out, ADMIN)
    assert refund.method == "pawapay" and refund.deposit_id == deposit.id and refund.status == "ACCEPTED"
    assert merchants.awaiting_review(session) == []

    gateway.complete_refund(refund.refund_id)
    _, out = run(session, billing.poll_refunds, T0 + timedelta(minutes=5))
    assert request.status == PlanRequestStatus.REFUNDED and merchant.plan is None
    assert "refunded" in body(out, merchant.phone) and "plan has ended" not in body(out, merchant.phone)
    invoice = session.execute(select(FiscalDocument).where(FiscalDocument.plan_request_id == request.id)).scalar_one()
    assert invoice.status == "CANCELLED"  # never reported to URA

    out = say(session, merchant.phone, "hi")
    assert "couldn't approve" in body(out, merchant.phone)
    with pytest.raises(merchants.ReviewError, match="not waiting"):
        merchants.approve(session, merchant, "boss", T0)


def test_turning_down_a_shop_that_paid_by_hand_records_the_refund(session):
    merchant = new_shop(session)
    request = plans.create_plan_request(session, merchant, "weekly_gold", T0)
    plans.approve_plan_request(session, request, "admin", T0)
    assert merchants.paid_by_hand(session, merchant)
    refund, _ = run(session, merchants.reject, merchant, "boss", "not a real shop", T0)
    assert (refund.method, refund.status) == ("manual", "COMPLETED") and request.status == PlanRequestStatus.REFUNDED
    assert session.query(Refund).count() == 1


def test_approving_starts_the_plan_from_the_review(session):
    merchant = new_shop(session)
    request = plans.create_plan_request(session, merchant, "weekly_gold", T0)
    plans.approve_plan_request(session, request, "admin", T0)
    later = T0 + timedelta(hours=5)
    start, out = run(session, merchants.approve, merchant, "boss", later)
    assert not start.queued and merchant.plan_starts == later and merchant.plan_ends == later + timedelta(days=7)
    assert "approved" in body(out, merchant.phone) and "approved by boss" in body(out, ADMIN)
    (template, values), = [m.template for m in out if m.phone == merchant.phone and m.template]
    assert template.name == "menions_shop_approved" and values == [merchant.shop_name, start.plan.name]


def _photo(name: str) -> str:
    folder = Path(get_settings().media_dir)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    path.write_bytes(b"jpg")
    return str(path)


def test_product_photos_of_a_turned_down_shop_are_deleted_after_the_retention_period(session):
    merchant = make_merchant(session, plan=None, status=MerchantStatus.REJECTED, reviewed_at=T0)
    merchant.sample_photos = [_photo("sample-rejected.jpg")]
    kept = make_merchant(session, plan=None, status=MerchantStatus.ACTIVE, reviewed_at=T0)
    kept.sample_photos = [_photo("sample-kept.jpg")]
    session.flush()
    days = get_settings().data_retention_days
    assert privacy.purge_old_data(session, T0 + timedelta(days=days - 1))["shops_turned_down"] == 0
    assert privacy.purge_old_data(session, T0 + timedelta(days=days + 1))["shops_turned_down"] == 1
    assert merchant.sample_photos == [] and not Path(get_settings().media_dir, "sample-rejected.jpg").exists()
    assert Path(kept.sample_photos[0]).exists()


def test_forget_deletes_product_photos(session):
    merchant = make_merchant(session, plan=None)
    merchant.sample_photos = [_photo("sample-forget.jpg")]
    session.flush()
    assert "product photos 1" in privacy.describe(session, merchant.phone)
    privacy.forget(session, merchant.phone, T0)
    assert merchant.sample_photos == [] and not Path(get_settings().media_dir, "sample-forget.jpg").exists()
