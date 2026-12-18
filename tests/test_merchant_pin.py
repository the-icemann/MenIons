"""The shop shares the customer's location for them (the customer can't, or isn't on WhatsApp)."""

from sqlalchemy import select

from app.models import AdminAlert, AreaCheck, OrderStatus
from tests.conftest import book, make_merchant, make_rider
from tests.test_bots import (
    body,
    buttons,
    fake_provider,  # noqa: F401 - autouse fixture
    pin,
    say,
    tap,
)
from tests.test_service_area import EDGE, FAR, INSIDE

S = OrderStatus


def test_the_shop_shares_the_pin_and_gets_the_code_to_pass_on(session):
    merchant = make_merchant(session)
    order = book(session, merchant)
    rider = make_rider(session)

    out = tap(session, merchant.phone, f"pin:{order.id}")
    assert "Where is" in body(out, merchant.phone)
    out = pin(session, merchant.phone, *INSIDE)

    assert order.status == S.READY and order.drop_lat == INSIDE[0]
    assert f"Delivery code: *{order.drop_code}*" in body(out, merchant.phone)
    assert "Accept job" in [b[1] for b in buttons(out, rider.phone)]


def test_far_away_is_refused_but_the_order_stays_open(session):
    merchant = make_merchant(session)
    order = book(session, merchant)
    tap(session, merchant.phone, f"pin:{order.id}")
    out = pin(session, merchant.phone, *FAR)
    assert "outside the area we serve" in body(out, merchant.phone)
    assert order.status == S.BOOKED and order.drop_lat is None
    out = pin(session, merchant.phone, *INSIDE)  # a second try still counts
    assert order.status == S.READY


def test_just_outside_goes_to_the_office(session):
    merchant = make_merchant(session)
    order = book(session, merchant)
    tap(session, merchant.phone, f"pin:{order.id}")
    out = pin(session, merchant.phone, *EDGE)
    assert order.status == S.BOOKED and order.area_check == AreaCheck.REVIEW
    assert "our office is checking" in body(out, merchant.phone)
    assert session.execute(select(AdminAlert).where(AdminAlert.kind == "area_review")).scalar_one()


def test_my_orders_offers_the_button_and_another_shops_order_is_refused(session):
    merchant = make_merchant(session)
    order = book(session, merchant)
    out = say(session, merchant.phone, "menu")
    out = tap(session, merchant.phone, "m:orders")
    assert (f"pin:{order.id}", "Share their location") in buttons(out, merchant.phone)

    other = make_merchant(session, shop_name="Other shop")
    out = tap(session, other.phone, f"pin:{order.id}")
    assert "couldn't find that order" in body(out, other.phone)
    assert order.status == S.BOOKED
