"""OWN_BIKES_ALLOWED off (the production default): every rider works on a company bike."""

import pytest

from app import shifts
from app.config import get_settings
from app.models import OrderStatus
from tests.conftest import T0, advance, book, make_merchant, make_rider, phone
from tests.test_apply import ADMIN, body, buttons, fake_provider, photo, say, tap  # noqa: F401 - fixture
from tests.test_shifts import DAY1, kla, make_bike, rostered
from tests.test_shifts import tap as tap_at


@pytest.fixture(autouse=True)
def company_bikes_only(monkeypatch):
    monkeypatch.setattr(get_settings(), "own_bikes_allowed", False)


def test_own_bikes_are_off_by_default_in_production_settings():
    from app.config import Settings

    assert Settings.model_fields["own_bikes_allowed"].default is False


def test_an_own_bike_rider_gets_no_jobs(session):
    rider = make_rider(session, own_bike=True, plate="UFA123B")  # allowed before the change
    assert not shifts.works_own_bike(rider) and not shifts.can_ride(session, rider, shifts.open_shift(session, rider))
    order = book(session, make_merchant(session))
    out = tap(session, rider.phone, f"acc:{order.id}")
    assert order.status == OrderStatus.BOOKED and "our bikes only" in body(out, rider.phone)


def test_a_rostered_rider_still_gets_jobs(session):
    rider = rostered(session, make_bike(session), "A")
    tap_at(session, rider.phone, "r:here", kla(f"{DAY1} 06:50"))
    tap_at(session, rider.phone, "r:bike_ok", kla(f"{DAY1} 06:51"))
    assert shifts.can_ride(session, rider, shifts.open_shift(session, rider))


def test_applicants_are_not_asked_for_a_plate(session, fake_provider):
    applicant = phone()
    tap(session, applicant, "app:apply")
    tap(session, applicant, "app:agree")
    say(session, applicant, "Musa Kato")
    say(session, applicant, "DL1234567")
    out = say(session, applicant, "CM90001234ABCD")
    assert "Where do you *live*" in body(out) and "own motorbike" not in body(out)
    say(session, applicant, "Kisugu zone, Makindye")
    say(session, applicant, "Nakato Sarah")
    say(session, applicant, "0701 234567")
    for _ in range(3):
        photo(session, applicant, fake_provider)
    out = photo(session, applicant, fake_provider)
    assert "Number plate" not in body(out) and ("app:submit", "Submit") in buttons(out, applicant)
    out = tap(session, applicant, "app:submit")
    assert "Application sent" in body(out, applicant)
    out = say(session, ADMIN, f"/rider approve {applicant}")
    assert "/roster" in body(out, ADMIN) and "ownbike" not in body(out, ADMIN)


def test_the_office_cannot_allow_an_own_bike(session):
    rider = make_rider(session, own_bike=False, plate="UFA123B")
    out = say(session, ADMIN, f"/rider ownbike {rider.phone} on")
    assert "aren't allowed for now" in body(out, ADMIN) and not rider.own_bike
    assert "only on a company bike" in body(say(session, ADMIN, f"/rider ownbike {rider.phone} off"), ADMIN)


def test_a_rider_added_by_hand_goes_on_the_roster(session):
    new = phone()
    out = say(session, ADMIN, f"/rider add {new} DL1234567 CM90001234ABCD - Musa K")
    assert "added" in body(out, ADMIN) and "/roster" in body(out, ADMIN)
    out = say(session, ADMIN, f"/rider add {phone()} DL1234568 CM90001234ABCE UFA123B Okello P")
    assert "UFA123B" in body(out, ADMIN) and "/roster" in body(out, ADMIN)  # a plate alone allows nothing
