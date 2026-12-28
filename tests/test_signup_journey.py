"""A sign-up's own page: what they told the website and how far they have got since, for those
who finished and those who stopped partway."""

from app.clock import utcnow
from app.dashboard import journey
from app.models import Conversation, MerchantStatus, RiderApplication, Signup, SignupStatus
from tests.conftest import make_merchant, make_rider, phone
from tests.test_billing import fake_provider  # noqa: F401 - autouse fixture
from tests.test_dashboard import signed_in, web  # noqa: F401 - web is a fixture


def _signup(session, kind="shop", **kwargs) -> Signup:
    now = utcnow()
    s = Signup(
        kind=kind,
        name=kwargs.pop("name", "Akello Grace"),
        phone=kwargs.pop("phone", None) or phone(),
        shop_name="Akello Styles" if kind == "shop" else None,
        sells="Dresses" if kind == "shop" else None,
        area="Ntinda",
        agreed_at=now,
        created_at=now,
        **kwargs,
    )
    session.add(s)
    session.flush()
    return s


def _talking(session, s: Signup, step: str | None) -> None:
    session.add(
        Conversation(
            phone=s.phone,
            role="unknown" if step and step.startswith("app:") else "merchant_pending",
            step=step,
            context={},
            last_inbound_at=utcnow(),
        )
    )
    session.flush()


def test_a_shop_that_stopped_partway_shows_the_question_it_stopped_at(web, session):  # noqa: F811
    signed_in(web, session)
    s = _signup(session, status=SignupStatus.ACTIVATED, activated_at=utcnow())
    _talking(session, s, "onb:samples")
    j = journey.journey(session, s)
    assert j.stage == "registering · at product photos" and j.tone == "warn"
    page = web.get(f"/admin/signups/{s.id}").text
    assert (
        "Akello Styles" in page and "Ntinda" in page and "waiting on their answer about <b>product photos</b>" in page
    )
    assert "Stopped at product photos" in page and "Read their chat" in page
    listing = web.get("/admin/signups").text
    assert f'data-href="/admin/signups/{s.id}"' in listing and "registering · at product photos" in listing


def test_a_shop_that_finished_links_to_its_page(web, session):  # noqa: F811
    signed_in(web, session)
    s = _signup(session, status=SignupStatus.ACTIVATED, activated_at=utcnow())
    shop = make_merchant(session, phone=s.phone)
    j = journey.journey(session, s)
    assert j.stage == "shop is live" and j.merchant == shop
    page = web.get(f"/admin/signups/{s.id}").text
    assert f'href="/admin/merchants/{shop.id}"' in page and "shop is live" in page
    shop.status = MerchantStatus.PENDING
    shop.held_request_id = None
    shop.trial_at = None
    session.flush()
    assert journey.journey(session, s).stage == "registered · no plan chosen"


def test_a_rider_from_application_to_rider(web, session):  # noqa: F811
    signed_in(web, session)
    s = _signup(session, kind="rider", name="Okello Peter", status=SignupStatus.ACTIVATED, activated_at=utcnow())
    _talking(session, s, "app:photo_lc1")
    assert journey.journey(session, s).stage == "applying · at the document photos"
    session.get(Conversation, s.phone).step = None
    app = RiderApplication(
        phone=s.phone,
        status="SUBMITTED",
        name="Okello Peter",
        permit_number="DL7654321",
        national_id="CM90001234ABCD",
        privacy_accepted_at=utcnow(),
        submitted_at=utcnow(),
        review_token="t" * 32,
    )
    session.add(app)
    session.flush()
    assert journey.journey(session, s).stage == "application waiting"
    app.status = "APPROVED"
    rider = make_rider(session, name="Okello Peter", on_shift=False)
    rider.phone = s.phone
    session.flush()
    j = journey.journey(session, s)
    assert j.stage == "rider · not started" and j.rider == rider
    page = web.get(f"/admin/signups/{s.id}").text
    assert f'href="/admin/riders/{rider.id}"' in page and f'href="/admin/applications/{app.id}"' in page


def test_someone_who_never_wrote_to_the_bot(web, session):  # noqa: F811
    signed_in(web, session)
    s = _signup(session)
    assert journey.journey(session, s).stage == "not on WhatsApp yet"
    page = web.get(f"/admin/signups/{s.id}").text
    assert "hasn't written to the bot" in page and "Read their chat" not in page
    assert web.get("/admin/signups/999999").status_code == 404


def test_every_bot_question_has_a_name():
    assert journey.step_label("onb:id_photo") == "the owner's or representative's ID"
    assert (
        journey.step_label("plan:choose") == "choosing a plan"
        and journey.step_label("plan:paynum") == "paying for the plan"
    )
    assert journey.step_label("r:code") is None and journey.step_label(None) is None
