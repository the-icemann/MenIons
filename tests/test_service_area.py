"""The service area: Kampala's five divisions plus Entebbe Road to Kajjansi; a grey zone that the
office decides; everything further refused."""

import pytest
from sqlalchemy import select

from app import service_area
from app.clock import utcnow
from app.config import get_settings
from app.models import AdminAlert, AdminEvent, AreaCheck, MerchantStatus, OrderStatus
from app.service_area import Where
from tests.conftest import book, make_merchant, phone
from tests.test_billing import fake_provider  # noqa: F401 - autouse fixture
from tests.test_bots import ADMIN, body, pin, say, tap
from tests.test_dashboard import STAFF, _as_admin, _sent, csrf, web  # noqa: F401 - web is a fixture

S = OrderStatus

PLACES = [
    ("City centre", 0.3136, 32.5811, Where.INSIDE),
    ("Nsambya", 0.2985, 32.5856, Where.INSIDE),
    ("Kawempe", 0.3793, 32.5574, Where.INSIDE),
    ("Ntinda", 0.3540, 32.6150, Where.INSIDE),
    ("Zana, Entebbe Road", 0.2536, 32.5612, Where.INSIDE),
    ("Lweza, Entebbe Road", 0.2246, 32.5475, Where.INSIDE),
    ("Lubowa, beside Entebbe Road", 0.2390, 32.5560, Where.INSIDE),
    ("Kajjansi town", 0.2105, 32.5427, Where.INSIDE),
    ("1 km past Kajjansi", 0.2015, 32.5415, Where.EDGE),
    ("Najjera, just over the city boundary", 0.3780, 32.6280, Where.EDGE),
    ("Bwebajja, 4 km past Kajjansi", 0.1738, 32.5401, Where.OUTSIDE),
    ("Kira", 0.3975, 32.6400, Where.OUTSIDE),
    ("Entebbe", 0.0512, 32.4637, Where.OUTSIDE),
    ("Gulu", 2.7724, 32.2881, Where.OUTSIDE),
]
INSIDE, EDGE, FAR = (0.3136, 32.5811), (0.3780, 32.6280), (2.7724, 32.2881)  # city, Najjera, Gulu


@pytest.mark.parametrize("name, lat, lng, where", PLACES, ids=[p[0] for p in PLACES])
def test_places(name, lat, lng, where):
    found = service_area.check(lat, lng)
    assert found.where == where
    assert (found.metres_outside == 0) == (where == Where.INSIDE)


def test_the_grey_zone_width_is_a_setting(monkeypatch):
    monkeypatch.setattr(get_settings(), "service_area_edge_m", 100)
    assert service_area.check(*EDGE).where == Where.OUTSIDE  # Najjera is about 160 m out
    monkeypatch.setattr(get_settings(), "service_area_edge_m", 3000)
    assert service_area.check(0.3975, 32.6400).where == Where.EDGE  # Kira, 2.2 km out


def _order(session, at=None):
    """A booked order. The dashboard runs on the real clock, so its tests book today: a drop
    goes back only to a plan that hasn't ended."""
    kwargs = {"at": at} if at else {}
    merchant = make_merchant(session, **kwargs)
    order = book(session, merchant, **kwargs)
    return merchant, order, merchant.drops_left


def test_a_customer_far_outside_is_refused_and_the_shop_gets_its_drop_back(session):
    merchant, order, left = _order(session)
    out = pin(session, order.customer_phone, *FAR)
    assert order.status == S.CANCELLED and order.area_check == AreaCheck.OUTSIDE
    assert merchant.drops_left == left + 1 and not order.drop_used
    assert "outside the area we serve" in body(out, order.customer_phone)
    assert "outside the area we deliver to" in body(out, merchant.phone) and "drop has been given back" in body(
        out, merchant.phone
    )


def test_a_customer_just_outside_waits_for_the_office(session):
    merchant, order, left = _order(session)
    out = pin(session, order.customer_phone, *EDGE)
    assert order.status == S.BOOKED and order.area_check == AreaCheck.REVIEW and order.drop_lat == EDGE[0]
    assert "office is checking" in body(out, order.customer_phone)
    assert f"{order.code} for {merchant.shop_name}" in body(out, ADMIN) and "just outside" in body(out, merchant.phone)
    alert = session.execute(select(AdminAlert).where(AdminAlert.kind == "area_review")).scalar_one()
    assert alert.order_id == order.id and merchant.drops_left == left  # the drop stays used while waiting
    assert "office is checking" in body(say(session, order.customer_phone, "Hello?"), order.customer_phone)

    # Sharing a location inside Kampala instead goes ahead at once.
    out = pin(session, order.customer_phone, *INSIDE)
    assert order.status == S.READY and order.area_check is None
    assert f"*{order.drop_code}*" in body(out, order.customer_phone)


def _wrote_today(session, *phones):
    """The dashboard sends on the real clock: these people wrote to us within WhatsApp's 24 hours."""
    from app.models import Role
    from app.router import touch_conversation

    for who in phones:
        touch_conversation(session, who, Role.CUSTOMER, utcnow())
    session.flush()


def test_an_admin_allows_a_delivery_just_outside(web, session, monkeypatch):  # noqa: F811
    merchant, order, _ = _order(session, utcnow())
    pin(session, order.customer_phone, *EDGE)
    _wrote_today(session, order.customer_phone, merchant.phone)
    _as_admin(web, session, monkeypatch)  # an admin, not an owner: they may decide this too
    page = web.get("/admin/approvals").text
    assert "Deliveries just outside the area (1)" in page and order.code in page

    done = web.post(f"/admin/orders/{order.id}/area/allow", data={"csrf": csrf(page)})
    assert "Allowed" in done.text
    session.refresh(order)
    assert order.status == S.READY and order.area_check == AreaCheck.ALLOWED
    sent = {m.phone: str(m.payload) for m in _sent()}
    assert order.drop_code in sent[order.customer_phone] and "Good news" in sent[order.customer_phone]
    event = session.execute(select(AdminEvent).where(AdminEvent.kind == "area_allowed")).scalar_one()
    assert event.email == STAFF and event.detail["order"] == order.code
    again = web.post(f"/admin/orders/{order.id}/area/refuse", data={"csrf": csrf(page)})
    assert "Already decided" in again.text and order.status == S.READY


def test_an_admin_refuses_a_delivery_just_outside(web, session, monkeypatch):  # noqa: F811
    merchant, order, left = _order(session, utcnow())
    pin(session, order.customer_phone, *EDGE)
    _wrote_today(session, order.customer_phone, merchant.phone)
    _as_admin(web, session, monkeypatch)
    page = web.get(f"/admin/orders/{order.id}").text
    assert "Just outside the area" in page and "Refuse: outside our area" in page
    done = web.post(f"/admin/orders/{order.id}/area/refuse", data={"csrf": csrf(page)})
    assert "Refused" in done.text
    session.refresh(order)
    session.refresh(merchant)
    assert order.status == S.CANCELLED and order.area_check == AreaCheck.REFUSED and merchant.drops_left == left + 1
    sent = " ".join(str(m.payload) for m in _sent() if m.phone == merchant.phone)
    assert "outside the area we deliver to" in sent
    assert "refused a delivery outside Kampala" in web.get("/admin/activity").text


def test_a_shop_outside_the_area_cannot_register(session):
    shop = phone()
    say(session, shop, "Hello")
    tap(session, shop, "onb:terms")
    tap(session, shop, "onb:start")
    say(session, shop, "Mukono Threads")
    say(session, shop, "Akello Grace")
    say(session, shop, "Clothes")
    tap(session, shop, "vol:3-5")
    out = pin(session, shop, 0.3533, 32.7553)  # Mukono
    assert "outside the area we serve" in body(out, shop)
    out = pin(session, shop, *INSIDE)
    assert "describe how a rider finds you" in body(out, shop)


def test_a_shop_in_the_grey_zone_is_flagged_for_review(web, session):  # noqa: F811
    from tests.test_dashboard import signed_in

    merchant = make_merchant(session, plan=None, status=MerchantStatus.PENDING, pickup_lat=EDGE[0], pickup_lng=EDGE[1])
    signed_in(web, session)
    assert "outside our area" in web.get(f"/admin/merchants/{merchant.id}").text
