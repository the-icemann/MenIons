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
    assert f"delivery code is *{order.drop_code}*" in body(out, merchant.phone)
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


def test_a_forwarded_location_is_a_maps_link_in_a_text_and_still_counts(session):
    merchant = make_merchant(session)
    order = book(session, merchant)
    make_rider(session)
    tap(session, merchant.phone, f"pin:{order.id}")
    out = say(session, merchant.phone, "\u200eLocation: https://maps.google.com/?q=0.312777,32.581524")
    assert order.status == S.READY and order.drop_lat == 0.312777 and order.drop_lng == 32.581524
    assert f"delivery code is *{order.drop_code}*" in body(out, merchant.phone)


def test_a_customer_can_forward_their_location_too(session):
    merchant = make_merchant(session)
    order = book(session, merchant)
    say(session, order.customer_phone, order.code)
    say(session, order.customer_phone, "https://www.google.com/maps/@0.3136,32.5811,17z")
    assert order.status == S.READY


def test_ordinary_text_is_not_mistaken_for_a_location():
    from datetime import UTC, datetime

    from app.events import TextMessage, as_location

    for text in ("Location: Kampala", "Bring 2, 3 bags", "https://maps.app.goo.gl/abc", "0.5,1"):
        event = TextMessage(provider_message_id="x", received_at=datetime.now(UTC), phone="+256700000000", text=text)
        assert as_location(event) is event
