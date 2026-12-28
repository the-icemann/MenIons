"""The dashboard as one connected whole: what the office is told on WhatsApp shows up on the
profile it is about, in the lists and next to the menu, and handling it there clears it everywhere."""

from sqlalchemy import select

from app import office, shifts
from app.clock import utcnow
from app.messaging import take_outbox
from app.models import AdminAlert, RiderApplication
from tests.conftest import book, make_merchant, make_rider, phone
from tests.test_billing import fake_provider  # noqa: F401 - autouse fixture
from tests.test_dashboard import csrf, signed_in, web  # noqa: F401 - the web fixture
from tests.test_shifts import DAY1, kla, make_bike, rostered


def test_a_no_show_is_kept_on_the_riders_page_not_only_sent_on_whatsapp(session):
    rider = rostered(session, make_bike(session), "A")
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 08:30"))
    (alert,) = session.execute(select(AdminAlert).where(AdminAlert.kind == "no_show")).scalars()
    assert alert.rider_id == rider.id and alert.resolved_at is None
    assert alert.data["text"].startswith("⚠️ No-show: Musa K")


def test_a_riders_alerts_show_on_their_page_and_handled_comes_back_there(web, session):  # noqa: F811
    signed_in(web, session)
    rider = make_rider(session)
    office.record(session, "bike_problem", "⚠️ EV-01: Musa reports a problem during their shift: \"brakes\"",
                  rider=rider)  # fmt: skip
    office.record(session, "bike_handed_back", "🔋 EV-01 handed back by Musa", rider=rider)  # news only
    session.flush()
    page = web.get(f"/admin/riders/{rider.id}").text
    assert "Needs attention here" in page and "Bike problem reported" in page and "brakes" in page
    assert "Bike handed back" not in page  # routine: not something to tackle
    assert f'value="/admin/riders/{rider.id}"' in page  # Handled comes back to this page
    listing = web.get("/admin/riders").text
    assert "Bike problem reported" in listing and f'href="/admin/riders/{rider.id}#attention"' in listing
    counts = web.get("/admin/notifications/count").json()
    assert counts["sections"]["riders"] == 1
    (open_one,) = session.execute(select(AdminAlert).where(AdminAlert.kind == "bike_problem")).scalars()
    done = web.post("/admin/notifications/done", follow_redirects=False,
                    data={"csrf": csrf(page), "ids": str(open_one.id), "back": f"/admin/riders/{rider.id}"})  # fmt: skip
    assert done.headers["location"].startswith(f"/admin/riders/{rider.id}?msg=")
    assert "Needs attention here" not in web.get(f"/admin/riders/{rider.id}").text
    assert web.get("/admin/notifications/count").json()["sections"]["riders"] == 0


def test_handled_never_goes_back_to_another_site(web, session):  # noqa: F811
    signed_in(web, session)
    page = web.get("/admin").text
    done = web.post("/admin/notifications/done", follow_redirects=False,
                    data={"csrf": csrf(page), "ids": "", "back": "//evil.test/admin/riders/1"})  # fmt: skip
    assert done.headers["location"].startswith("/admin/notifications?")


def test_a_deliverys_alert_shows_on_the_delivery_the_shop_and_the_list(web, session):  # noqa: F811
    signed_in(web, session)
    shop = make_merchant(session)
    rider = make_rider(session)
    order = book(session, shop)
    office.record(session, "job_given_back", f"↩️ Musa gave back {order.code}: flat tyre.", rider=rider, order=order)
    session.flush()
    assert "Job given back" in web.get(f"/admin/orders/{order.id}").text
    shop_page = web.get(f"/admin/merchants/{shop.id}").text
    assert "Needs attention here" in shop_page and "Job given back" in shop_page
    assert f'href="/admin/orders/{order.id}"' in shop_page  # the card links to the delivery
    assert "Job given back" in web.get("/admin/orders").text
    assert "Job given back" in web.get("/admin/merchants").text
    feed = web.get("/admin/notifications").text
    assert f'href="/admin/orders/{order.id}"' in feed  # Needs tackling links to it too


def test_deliveries_can_be_listed_for_one_shop_or_one_rider(web, session):  # noqa: F811
    signed_in(web, session)
    one, other = make_merchant(session, shop_name="Akello Styles"), make_merchant(session, shop_name="Other Shop")
    mine, theirs = book(session, one), book(session, other)
    page = web.get(f"/admin/orders?shop={one.id}").text
    assert mine.code in page and theirs.code not in page and "shop: <a" in page
    assert f"&amp;shop={one.id}" in page  # the tabs keep the filter
    rider = make_rider(session)
    mine.rider_id = rider.id
    session.flush()
    page = web.get(f"/admin/orders?rider={rider.id}").text
    assert mine.code in page and theirs.code not in page


def test_a_riders_page_shows_the_documents_from_their_application(web, session):  # noqa: F811
    signed_in(web, session)
    rider = make_rider(session, name="Okello Peter", guarantor_name="Achen Grace", guarantor_phone=phone())
    session.add(RiderApplication(
        phone=rider.phone, status="APPROVED", name="Okello Peter", permit_number="DL7654321",
        national_id="CM90001234ABCD", privacy_accepted_at=utcnow(), submitted_at=utcnow(), review_token="t" * 32,
        photos={"permit": "media/a.jpg", "id": "media/b.jpg", "lc1": "media/c.jpg"},
    ))  # fmt: skip
    session.flush()
    (application,) = session.execute(select(RiderApplication)).scalars()
    page = web.get(f"/admin/riders/{rider.id}").text
    for kind in ("permit", "id", "lc1"):
        assert f"/admin/applications/{application.id}/photos/{kind}" in page
    assert "Driving permit" in page and "LC1 letter" in page and "Selfie" not in page
    assert "Achen Grace" in page and f"/admin/applications/{application.id}" in page
    added = make_rider(session)  # by the office, with /rider add
    assert "added by the office" in web.get(f"/admin/riders/{added.id}").text


def test_list_tabs_and_the_menu_show_counts(web, session):  # noqa: F811
    signed_in(web, session)
    make_merchant(session)
    make_merchant(session)
    page = web.get("/admin/merchants").text
    assert 'All <span class="n">2</span>' in page
    assert 'data-section="merchants"' in page and 'data-section="riders"' in page
