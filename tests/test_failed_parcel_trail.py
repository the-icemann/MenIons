"""A failed parcel's trail: arrival check-in at the customer's, the way back to the shop through
the office, and the office's review of the failure (which can give the drop back)."""

from datetime import timedelta

import pytest
from sqlalchemy import select

from app import orders, parcels, shifts
from app.bots import effects
from app.clock import utcnow
from app.config import get_settings
from app.messaging import take_outbox
from app.models import AdminAlert, CheckIn, EventKind, OrderEvent, OrderStatus, ParcelReturn
from tests.conftest import T0, advance, arrive, book, make_merchant, make_rider
from tests.test_billing import run
from tests.test_bots import ADMIN, body, buttons, say, tap

S, R = OrderStatus, ParcelReturn
OFFICE = (0.2986, 32.5926)


@pytest.fixture(autouse=True)
def office(monkeypatch):
    monkeypatch.setattr(get_settings(), "office_location", f"{OFFICE[0]},{OFFICE[1]}")


def _link(session, order, purpose) -> CheckIn:
    return session.execute(
        select(CheckIn).where(CheckIn.order_id == order.id, CheckIn.purpose == purpose).order_by(CheckIn.id.desc())
    ).scalars().first()  # fmt: skip


def _check_in(session, ci, lat, lng, at, accuracy=10):
    """What the check-in page does with the phone's position."""
    rider = shifts.record_check_in(session, ci, lat, lng, accuracy, at)
    parcels.record(session, ci, rider, at)
    return take_outbox(session)


def _alerts(session, kind):
    return session.execute(select(AdminAlert).where(AdminAlert.kind == kind)).scalars().all()


def _out_for_delivery(session):
    merchant, rider = make_merchant(session), make_rider(session)
    order = advance(session, book(session, merchant), rider, S.PICKED_UP)
    return merchant, rider, order


def _failed(session):
    merchant, rider, order = _out_for_delivery(session)
    arrive(session, order, rider, at=T0 + timedelta(minutes=5))
    orders.transition(session, order, S.FAILED, "rider", rider.id, {"reason": "unreachable"}, at=T0 + timedelta(minutes=6))
    return merchant, rider, order


# --- Arrival ---------------------------------------------------------------------------------------


def test_the_rider_checks_in_at_the_customer_and_the_office_sees_it_on_the_dashboard_only(session):
    _, rider, order = _out_for_delivery(session)
    assert effects.job_buttons(order)[0] == (f"arr:{order.id}", "I've arrived")
    out = tap(session, rider.phone, f"arr:{order.id}")
    assert "/c/" in body(out, rider.phone)
    ci = _link(session, order, "arrival")
    again = tap(session, rider.phone, f"arr:{order.id}")  # tapping twice reuses the same link
    assert ci.token in body(again, rider.phone)

    out = _check_in(session, ci, order.drop_lat + 0.0003, order.drop_lng, ci.requested_at + timedelta(minutes=2))
    assert 30 <= ci.distance_m <= 40
    assert "Arrival recorded" in body(out, rider.phone) and body(out, ADMIN) == ""  # no WhatsApp to the office
    (alert,) = _alerts(session, "rider_arrived")
    assert alert.order_id == order.id and alert.data["distance_m"] == ci.distance_m
    assert orders.arrival(session, order) == ci


def test_a_check_in_far_from_the_pin_is_flagged_but_the_rider_can_still_fail_it(session):
    _, rider, order = _out_for_delivery(session)
    tap(session, rider.phone, f"arr:{order.id}")
    ci = _link(session, order, "arrival")
    _check_in(session, ci, order.drop_lat + 0.02, order.drop_lng, ci.requested_at + timedelta(minutes=2))
    assert ci.distance_m > 2000 and len(_alerts(session, "arrival_far")) == 1
    out = tap(session, rider.phone, f"fl:{order.id}")
    assert "fr:" in str(out[-1].sections)
    out = tap(session, rider.phone, f"fr:{order.id}:unreachable")
    assert order.status == S.FAILED and "⚠️ The rider checked in 2." in body(out, ADMIN)


def test_an_arrival_from_before_the_parcel_was_collected_again_does_not_count(session):
    merchant, rider, order = _failed(session)
    say(session, ADMIN, f"/reschedule {order.code}")
    advance(session, order, rider, S.PICKED_UP, at=T0 + timedelta(hours=1))
    assert orders.arrival(session, order) is None
    with pytest.raises(orders.TransitionConditionFailed, match="customer's place"):
        orders.transition(session, order, S.FAILED, "rider", rider.id, {"reason": "refused"}, at=T0 + timedelta(hours=2))


def test_the_office_can_mark_it_not_delivered_when_the_rider_cannot_check_in(session):
    _, rider, order = _out_for_delivery(session)
    out = say(session, ADMIN, f"/notdelivered {order.code} refused")
    assert order.status == S.FAILED and order.parcel_return == R.WITH_RIDER
    assert (f"ret:{order.id}", "Parcel at office") in buttons(out, rider.phone)
    assert "the reason is one of" in body(say(session, ADMIN, f"/notdelivered {order.code} bored"))


# --- The way back ---------------------------------------------------------------------------------


def test_a_failed_parcel_goes_back_through_the_office_to_the_shop(session):
    merchant, rider, order = _failed(session)
    assert order.parcel_return == R.WITH_RIDER and order.failure_review is None

    tap(session, rider.phone, f"ret:{order.id}")
    ci = _link(session, order, "parcel_return")
    out = _check_in(session, ci, OFFICE[0], OFFICE[1] + 0.0005, ci.requested_at + timedelta(minutes=1))
    assert order.parcel_return == R.DROPPED_OFF and ci.distance_m < 100 and "recorded at the office" in body(out)
    assert len(_alerts(session, "parcel_back")) == 1

    with pytest.raises(parcels.ParcelError):  # not received yet: no outcome
        parcels.office_step(session, order, "shop_collects", "boss@menions.test", T0)
    _, out = run(session, parcels.office_step, order, "received", "boss@menions.test", T0 + timedelta(hours=1))
    assert order.parcel_return == R.RECEIVED
    _, out = run(session, parcels.office_step, order, "shop_collects", "boss@menions.test", T0 + timedelta(hours=1))
    assert "waiting for you at the Menions office" in body(out, merchant.phone)
    _, out = run(session, parcels.office_step, order, "back_with_shop", "boss@menions.test", T0 + timedelta(hours=3))
    assert order.parcel_return == R.BACK_WITH_SHOP and order.status == S.FAILED
    steps = session.execute(
        select(OrderEvent.data["step"].astext).where(OrderEvent.order_id == order.id,
                                                     OrderEvent.kind == EventKind.PARCEL_RETURN).order_by(OrderEvent.id)
    ).scalars().all()  # fmt: skip
    assert steps == ["dropped_off", "received", "shop_collects", "back_with_shop"]


def test_a_parcel_back_far_from_the_office_is_flagged(session):
    _, rider, order = _failed(session)
    tap(session, rider.phone, f"ret:{order.id}")
    ci = _link(session, order, "parcel_return")
    _check_in(session, ci, 0.3476, 32.5825, ci.requested_at + timedelta(minutes=1))
    assert len(_alerts(session, "parcel_back_far")) == 1 and not _alerts(session, "parcel_back")


def test_a_parcel_not_back_after_two_hours_is_flagged_hourly_and_the_rider_reminded_once(session):
    _, rider, order = _failed(session)
    failed_at = T0 + timedelta(minutes=6)
    _, out = run(session, parcels.watch, failed_at + timedelta(hours=1))
    assert not _alerts(session, "parcel_not_back")
    _, out = run(session, parcels.watch, failed_at + timedelta(hours=2, minutes=1))
    assert len(_alerts(session, "parcel_not_back")) == 1 and "still isn't back" in body(out, rider.phone)
    _, out = run(session, parcels.watch, failed_at + timedelta(hours=2, minutes=30))
    assert len(_alerts(session, "parcel_not_back")) == 1
    _, out = run(session, parcels.watch, failed_at + timedelta(hours=3, minutes=2))
    assert len(_alerts(session, "parcel_not_back")) == 2 and body(out, rider.phone) == ""


# --- The review and the drop -------------------------------------------------------------------------


def test_giving_the_drop_back_then_a_redelivery_uses_a_drop(session):
    merchant, rider, order = _failed(session)
    left = merchant.drops_left
    reply, out = run(session, parcels.review_failure, order, "boss", True, "", T0 + timedelta(hours=1))
    assert merchant.drops_left == left + 1 and order.failure_review == "drop_returned" and not order.drop_used
    assert "your drop is back" in body(out, merchant.phone) and "given back" in reply
    with pytest.raises(parcels.ParcelError, match="already reviewed"):
        parcels.review_failure(session, order, "boss", False, "changed my mind", T0)

    run(session, parcels.office_step, order, "received", "boss", T0 + timedelta(hours=1))
    orders.transition(session, order, S.READY, "admin", "boss", at=T0 + timedelta(hours=2))
    assert merchant.drops_left == left and order.drop_used and order.parcel_return == R.REDELIVERY


def test_keeping_the_drop_needs_a_reason_and_the_redelivery_is_free(session):
    merchant, rider, order = _failed(session)
    left = merchant.drops_left
    with pytest.raises(parcels.ParcelError, match="reason"):
        parcels.review_failure(session, order, "boss", False, "  ", T0)
    _, out = run(session, parcels.review_failure, order, "boss", False, "the address you gave was wrong", T0)
    assert order.failure_review == "drop_kept" and merchant.drops_left == left
    assert "the address you gave was wrong" in body(out, merchant.phone)
    orders.transition(session, order, S.READY, "admin", "boss", at=T0 + timedelta(hours=2))
    assert merchant.drops_left == left


def test_a_redelivery_with_no_drops_left_is_refused(session):
    merchant, rider, order = _failed(session)
    run(session, parcels.review_failure, order, "boss", True, "", T0 + timedelta(hours=1))
    merchant.drops_left = 0
    with pytest.raises(orders.TransitionConditionFailed, match="no drop for a re-delivery"):
        orders.transition(session, order, S.READY, "admin", "boss", at=T0 + timedelta(hours=2))
    assert order.status == S.FAILED


def test_a_drop_from_a_plan_that_has_ended_cannot_go_back(session):
    merchant, rider, order = _failed(session)
    reply, out = run(session, parcels.review_failure, order, "boss", True, "", merchant.plan_ends + timedelta(hours=1))
    assert "has ended" in reply and "expired with it" in body(out, merchant.phone)


# --- The dashboard ---------------------------------------------------------------------------------


def test_the_dashboard_reviews_and_moves_a_failed_parcel(session, monkeypatch):
    from tests.test_dashboard import csrf, signed_in, web  # noqa: F401 - the fixture is used by name

    gen = web.__wrapped__(session, monkeypatch)
    client = next(gen)
    try:
        signed_in(client, session)
        merchant, rider, order = _failed(session)
        merchant.plan_ends = utcnow() + timedelta(days=7)  # the drop's plan is still running today
        page = client.get(f"/admin/orders/{order.id}")
        assert "Approve: give the drop back" in page.text and "Received at the office" in page.text
        assert order.code in client.get("/admin/approvals").text
        left = merchant.drops_left
        done = client.post(f"/admin/orders/{order.id}/review/give_back", data={"csrf": csrf(page.text)})
        assert "drop given back" in done.text and merchant.drops_left == left + 1
        done = client.post(f"/admin/orders/{order.id}/parcel/received", data={"csrf": csrf(page.text)})
        assert order.parcel_return == R.RECEIVED and "Re-deliver" in done.text
        done = client.post(f"/admin/orders/{order.id}/parcel/redeliver", data={"csrf": csrf(page.text)})
        assert order.status == S.READY and "used one of the shop" in done.text
        assert order.code not in client.get("/admin/approvals").text.split("Failed deliveries")[1].split("<h2>")[0]
    finally:
        gen.close()
