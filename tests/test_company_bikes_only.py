"""Menions riders work on Menions bikes only: no own motorbikes, and no number plate kept for a rider."""

from app import shifts
from app.config import Settings
from app.models import OrderStatus, Rider, RiderApplication
from tests.conftest import book, make_merchant, make_rider, phone
from tests.test_apply import ADMIN, apply_fully, body, fake_provider, say, tap  # noqa: F401 - fixture
from tests.test_shifts import DAY1, kla, make_bike, rostered
from tests.test_shifts import tap as tap_at


def test_there_is_no_own_bike_switch_or_plate_left():
    assert "own_bikes_allowed" not in Settings.model_fields
    assert not hasattr(Rider, "own_bike") and not hasattr(Rider, "plate")
    assert not hasattr(RiderApplication, "plate")


def test_a_rider_without_a_bike_gets_no_jobs(session):
    rider = make_rider(session, on_shift=False)
    rider.on_shift = True  # on shift, but with no company bike
    assert not shifts.can_ride(session, rider, shifts.open_shift(session, rider))
    order = book(session, make_merchant(session))
    out = tap(session, rider.phone, f"acc:{order.id}")
    assert order.status == OrderStatus.BOOKED and "our bikes only" in body(out, rider.phone)


def test_go_on_shift_without_a_rostered_bike_starts_nothing(session):
    rider = make_rider(session, on_shift=False)
    out = tap(session, rider.phone, "r:on")
    assert shifts.open_shift(session, rider) is None and not rider.on_shift
    assert "Job offers will come here" not in body(out, rider.phone)


def test_a_rostered_rider_gets_jobs(session):
    rider = rostered(session, make_bike(session), "A")
    tap_at(session, rider.phone, "r:here", kla(f"{DAY1} 06:50"))
    tap_at(session, rider.phone, "r:bike_ok", kla(f"{DAY1} 06:51"))
    assert shifts.can_ride(session, rider, shifts.open_shift(session, rider))


def test_approving_points_to_the_roster(session, fake_provider):  # noqa: F811
    applicant = phone()
    assert "Application sent" in body(apply_fully(session, applicant, fake_provider), applicant)
    out = say(session, ADMIN, f"/rider approve {applicant}")
    assert "/roster" in body(out, ADMIN) and "ownbike" not in body(out, ADMIN)


def test_there_is_no_ownbike_command(session):
    rider = make_rider(session)
    assert "ownbike" not in body(say(session, ADMIN, "/help"), ADMIN)
    out = say(session, ADMIN, f"/rider ownbike {rider.phone} on")
    assert "/rider add PHONE PERMIT-NO NIN Name" in body(out, ADMIN)


def test_a_rider_added_by_hand_has_no_plate_and_goes_on_the_roster(session):
    new = phone()
    out = say(session, ADMIN, f"/rider add {new} DL1234567 CM90001234ABCD Musa K")
    assert "added" in body(out, ADMIN) and "/roster" in body(out, ADMIN)
    rider = session.query(Rider).filter_by(phone=new).one()
    assert (rider.name, rider.permit_number, rider.national_id) == ("Musa K", "DL1234567", "CM90001234ABCD")
    old_form = phone()  # with "-" where the plate went: still understood
    say(session, ADMIN, f"/rider add {old_form} DL1234568 CM90001234ABCE - Okello P")
    assert session.query(Rider).filter_by(phone=old_form).one().name == "Okello P"


def test_the_old_add_form_with_a_plate_or_none_is_understood(session):
    for token, name in (("none", "Musa K"), ("UFA123B", "Okello P"), ("-", "Akello G")):
        who = phone()
        say(session, ADMIN, f"/rider add {who} DL1234567 CM90001234ABCD {token} {name}")
        assert session.query(Rider).filter_by(phone=who).one().name == name
    umaru = phone()  # a name starting with U is not a plate
    say(session, ADMIN, f"/rider add {umaru} DL1234567 CM90001234ABCD Umaru Musa")
    assert session.query(Rider).filter_by(phone=umaru).one().name == "Umaru Musa"
