"""The day of a rider: the message an hour before the shift, "I'm at the office" and "I can't
come", who is not asked again, the location links during the shift, cover and bike repairs."""

import pytest
from sqlalchemy import select

from app import shifts
from app.config import get_settings
from app.messaging import take_outbox
from app.models import CheckIn, OrderStatus
from app.whatsapp import templates
from tests.conftest import advance, book, make_merchant, make_rider
from tests.test_shifts import (  # noqa: F401
    ADMIN,
    DAY1,
    body,
    buttons,
    fake_provider,
    kla,
    make_bike,
    open_shift,
    photo,
    rostered,
    say,
    tap,
)

S = OrderStatus
OFFICE = (0.2986, 32.5926)


def at(clock):
    return kla(f"{DAY1} {clock}")


def watch(session, clock):
    take_outbox(session)
    shifts.watch(session, at(clock))
    return take_outbox(session)


def start(session, rider, clock="07:00"):
    tap(session, rider.phone, "r:here", at(clock))
    tap(session, rider.phone, "r:bike_ok", at(clock))
    return open_shift(session, rider)


def check_in(session, rider, clock):
    shifts.record_check_in(session, links(session, rider)[-1], *OFFICE, 10, at(clock))


def hand_back(session, rider, clock):
    tap(session, rider.phone, "r:off", at(clock))
    photo(session, rider.phone, at(clock))
    photo(session, rider.phone, at(clock))
    tap(session, rider.phone, "r:photos_done", at(clock))
    return say(session, rider.phone, "60", at(clock))


def links(session, rider):
    q = select(CheckIn).where(CheckIn.rider_id == rider.id).order_by(CheckIn.id)
    return session.execute(q).scalars().all()


@pytest.fixture
def two(session):
    bike = make_bike(session)
    return bike, rostered(session, bike, "A"), rostered(session, bike, "B", name="Okello P")


# --- The message before the shift -----------------------------------------------------------------


def test_each_rider_is_asked_an_hour_before_their_own_shift(session, two):
    _, musa, okello = two
    assert watch(session, "05:59") == []
    (message,) = watch(session, "06:00")
    assert message.phone == musa.phone and message.buttons == shifts.ARRIVAL_BUTTONS
    assert watch(session, "06:05") == []
    start(session, musa, "06:55")
    assert okello.phone not in {m.phone for m in watch(session, "12:59")}
    asked = [m for m in watch(session, "13:00") if m.buttons == shifts.ARRIVAL_BUTTONS]
    assert [m.phone for m in asked] == [okello.phone]


def test_a_rider_not_on_the_roster_is_not_asked(session):
    make_rider(session, on_shift=False, own_bike=False)
    assert watch(session, "06:00") == []


def test_the_template_buttons_work_like_ours(session, two):
    _, musa, okello = two
    here, cant = templates.SHIFT_TODAY.quick_replies
    assert [label for _, label in shifts.ARRIVAL_BUTTONS] == [here, cant]
    tap(session, musa.phone, here.replace("'", "’"), at("06:50"))
    assert open_shift(session, musa).kind == "day"
    assert "can't come" in body(tap(session, okello.phone, cant, at("13:05")), ADMIN)


def test_i_cant_come_tells_the_office_and_stops_the_messages(session, two):
    bike, musa, _ = two
    out = tap(session, musa.phone, "r:cant", at("06:10"))
    assert "Musa K can't come for today's day shift" in body(out, ADMIN)
    assert "/startshift THEIR-PHONE EV-01" in body(out, ADMIN)
    assert open_shift(session, musa) is None
    assert body(tap(session, musa.phone, "r:cant", at("06:11")), ADMIN) == ""  # told once
    assert watch(session, "08:00") == [] and watch(session, "08:30") == []
    assert "couldn't come" in body(say(session, ADMIN, "/shifts", at("09:00")), ADMIN)
    tap(session, musa.phone, "r:here", at("08:20"))  # changed their mind in time
    assert open_shift(session, musa).bike_id == bike.id


def test_too_early_says_when(session, two):
    _, musa, okello = two
    assert "evening shift, today at 14:00" in body(tap(session, okello.phone, "r:here", at("09:00")))
    assert open_shift(session, okello) is None


# --- A rider who has worked is not asked again --------------------------------------------------------


def test_no_more_join_messages_after_finishing(session, two):
    _, musa, okello = two
    start(session, musa)
    hand_back(session, musa, "08:00")  # early, before the collection deadline
    assert not musa.on_shift
    for clock in ("08:01", "08:30", "09:00", "12:00"):
        assert [m for m in watch(session, clock) if m.phone == musa.phone] == []
    assert {m.phone for m in watch(session, "13:00")} == {okello.phone}
    # Writing to us, or tapping this morning's button again, doesn't invite or start them either.
    out = say(session, musa.phone, "thanks", at("08:10"))
    assert "r:here" not in dict(buttons(out, musa.phone))
    out = tap(session, musa.phone, "r:here", at("08:11"))
    assert "already worked your shift today" in body(out) and open_shift(session, musa) is None
    assert "tomorrow at 07:00" in body(out)


def test_a_rider_who_covered_the_day_is_not_asked_for_the_evening(session, two):
    bike, musa, okello = two
    tap(session, musa.phone, "r:cant", at("06:05"))
    out = say(session, ADMIN, f"/startshift {okello.phone} EV-01", at("06:50"))
    assert "Started Okello P's day shift on EV-01" in body(out, ADMIN)
    assert "Day shift started at 06:50 on EV-01" in body(out, okello.phone)
    shift = open_shift(session, okello)
    assert (shift.kind, shift.bike_id, shift.scheduled_end) == ("day", bike.id, at("14:00"))
    tap(session, okello.phone, "r:bike_ok", at("06:55"))
    check_in(session, okello, "06:56")
    out = watch(session, "13:00")
    assert [m for m in out if m.buttons == shifts.ARRIVAL_BUTTONS] == []
    assert "Okello P is on the roster for the evening shift" in body(out, ADMIN)
    hand_back(session, okello, "14:00")
    out = watch(session, "15:00") + watch(session, "15:30")
    assert out == []  # no last call, no no-show
    # The office can still give them the evening.
    say(session, ADMIN, f"/startshift {okello.phone}", at("15:31"))
    assert open_shift(session, okello).kind == "evening"


def test_moving_group_after_a_shift_brings_no_second_invitation(session, two):
    _, musa, okello = two
    start(session, musa)
    hand_back(session, musa, "12:00")
    okello.rotation_group = okello.bike_id = None
    musa.rotation_group = "B"
    out = watch(session, "13:00")
    assert [m for m in out if m.phone == musa.phone] == [] and "already worked today" in body(out, ADMIN)


def test_after_a_system_close_the_rider_can_come_back(session, two):
    _, musa, _ = two
    shift = start(session, musa)
    shifts.end_shift(session, musa, shift, at("09:00"), "idle", actor="system")
    tap(session, musa.phone, "r:here", at("09:10"))
    assert open_shift(session, musa).kind == "day"


# --- Location ---------------------------------------------------------------------------------------


def test_a_new_location_link_every_two_hours_and_the_office_hears_if_its_ignored(session, two):
    _, musa, _ = two
    start(session, musa)
    first = links(session, musa)[0]
    shifts.record_check_in(session, first, *OFFICE, 10, at("07:02"))
    assert watch(session, "09:01") == []
    assert "Where are you now?" in body(watch(session, "09:02"), musa.phone)
    assert [c.purpose for c in links(session, musa)] == ["shift_start", "during_shift"]
    assert "Reminder" in body(watch(session, "09:08"), musa.phone)
    assert watch(session, "09:37") == []
    assert "hasn't opened the location link sent at 09:02" in body(watch(session, "09:38"), ADMIN)
    assert watch(session, "09:45") == []  # once
    assert "Where are you now?" in body(watch(session, "11:02"), musa.phone)


def test_no_location_link_while_carrying_a_parcel(session, two):
    _, musa, _ = two
    start(session, musa)
    shifts.record_check_in(session, links(session, musa)[0], *OFFICE, 10, at("07:02"))
    order = advance(session, book(session, make_merchant(session)), musa, S.PICKED_UP, at=at("09:00"))
    assert watch(session, "09:30") == []
    advance(session, order, musa, S.DELIVERED, at=at("09:40"))
    assert "Where are you now?" in body(watch(session, "09:41"), musa.phone)


def test_an_expired_link_is_replaced_in_soft_mode_too(session):
    rider = make_rider(session, on_shift=False)
    tap(session, rider.phone, "r:on", at("07:30"))
    assert "/c/" not in body(say(session, rider.phone, "ok", at("08:00")))
    assert "/c/" in body(say(session, rider.phone, "the link expired", at("11:00")))


def test_checking_in_away_from_the_office_gives_no_jobs(session, client, two, monkeypatch, fake_provider):  # noqa: F811
    _, musa, _ = two
    monkeypatch.setattr(get_settings(), "office_location", "0.2986,32.5926")
    say(session, ADMIN, "/shifts", at("06:50"))  # the office has written today, so alerts reach it
    start(session, musa)
    monkeypatch.setattr("app.checkin.utcnow", lambda: at("07:05"))
    far = links(session, musa)[0]
    reply = client.post(f"/c/{far.token}", json={"lat": 0.3476, "lng": 32.5825, "accuracy": 15})
    assert reply.json() == {"ok": True, "away": True} and far.at_office is False
    assert any("checked in about 5.6 km away" in str(m.payload) for m in fake_provider.sent if m.phone == ADMIN)
    assert not shifts.can_get_offers(session, musa, at("07:06"))
    assert "wasn't at the office" in body(tap(session, musa.phone, "r:open", at("07:06")))
    near = links(session, musa)[1]
    assert client.post(f"/c/{near.token}", json={"lat": 0.2990, "lng": 32.5930, "accuracy": 20}).json() == {"ok": True}
    assert near.at_office and shifts.can_get_offers(session, musa, at("07:08"))


def test_the_office_can_excuse_a_wrong_position(session, two, monkeypatch):
    _, musa, _ = two
    monkeypatch.setattr(get_settings(), "office_location", "0.2986,32.5926")
    start(session, musa)
    shifts.record_check_in(session, links(session, musa)[0], 0.3476, 32.5825, 15, at("07:05"))
    assert not shifts.can_get_offers(session, musa, at("07:06"))
    say(session, ADMIN, f"/checkin waive {musa.phone}", at("07:07"))
    assert shifts.can_get_offers(session, musa, at("07:08"))


# --- Bikes --------------------------------------------------------------------------------------------


def test_no_jobs_without_something_to_ride(session):
    rider = make_rider(session, on_shift=False, own_bike=False, plate="UEX123A")
    out = tap(session, rider.phone, "r:on", at("09:00"))
    assert open_shift(session, rider) is None and "no bike or shifts yet" in body(out)
    assert "isn't rostered now" in body(say(session, ADMIN, f"/startshift {rider.phone}", at("09:01")), ADMIN)
    say(session, ADMIN, f"/rider ownbike {rider.phone} on", at("09:02"))
    tap(session, rider.phone, "r:on", at("09:03"))
    assert shifts.can_get_offers(session, rider, at("09:04"))


def test_an_unsafe_bike_stops_jobs_until_the_office_says_fixed(session, two):
    bike, musa, _ = two
    tap(session, musa.phone, "r:here", at("07:00"))
    tap(session, musa.phone, "r:bike_bad", at("07:01"))
    say(session, musa.phone, "Brakes do not work", at("07:02"))
    assert not shifts.can_get_offers(session, musa, at("07:03"))
    assert "NOT safe to ride" in body(tap(session, musa.phone, "r:ride_no", at("07:03")), ADMIN)
    assert "OUT OF USE" in body(say(session, ADMIN, "/bikes", at("07:04")), ADMIN)
    assert "fixed: you can take jobs" in body(say(session, ADMIN, "/bike fixed EV-01", at("08:00")), musa.phone)
    assert bike.repair_since is None and shifts.can_get_offers(session, musa, at("08:01"))


def test_a_problem_during_the_shift_that_is_safe_to_ride(session, two):
    _, musa, _ = two
    start(session, musa)
    tap(session, musa.phone, "r:bike_bad", at("10:00"))
    assert "during their shift" in body(say(session, musa.phone, "Mirror is loose", at("10:01")), ADMIN)
    assert not shifts.can_get_offers(session, musa, at("10:02"))
    tap(session, musa.phone, "r:ride_ok", at("10:03"))
    assert shifts.can_get_offers(session, musa, at("10:04"))


def test_a_bike_out_for_repair_at_the_start_and_a_replacement(session, two):
    _, musa, _ = two
    spare = make_bike(session, code="EV-02", plate="UFB456C")
    say(session, ADMIN, "/bike repair EV-01 flat tyre", at("06:00"))
    out = tap(session, musa.phone, "r:here", at("06:50"))
    assert "out for repair" in body(out, musa.phone) and "/bike fixed EV-01" in body(out, ADMIN)
    assert "out for repair" in body(say(session, ADMIN, f"/startshift {musa.phone} EV-01", at("06:51")), ADMIN)
    say(session, ADMIN, f"/endshift {musa.phone}", at("06:52"))
    say(session, ADMIN, f"/startshift {musa.phone} EV-02", at("06:53"))
    assert open_shift(session, musa).bike_id == spare.id


def test_a_bike_in_use_cant_be_given_to_someone_else(session, two):
    _, musa, _ = two
    start(session, musa)
    other = make_rider(session, on_shift=False, name="Nakato S")
    assert "is on shift with EV-01 now" in body(
        say(session, ADMIN, f"/startshift {other.phone} EV-01", at("09:00")), ADMIN
    )


def test_a_warning_when_the_shift_is_nearly_over(session, two):
    _, musa, _ = two
    start(session, musa)
    shifts.record_check_in(session, links(session, musa)[0], *OFFICE, 10, at("07:02"))
    out = watch(session, "13:31")
    assert "Your shift ends at 14:00" in body(out, musa.phone)
    assert ("r:off", "Hand over bike") in buttons(out, musa.phone)
    assert musa.phone not in {m.phone for m in watch(session, "13:40")}
