"""Rider shifts: the roster and rotation, starting shifts by message, GPS check-ins, bike
handovers, the worker's watch, the admin commands, and what the clean-up does to locations."""

import itertools
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app import messaging, privacy, router, shifts
from app.clock import KAMPALA
from app.config import get_settings
from app.events import ButtonReply, MediaReceived, TextMessage
from app.messaging import take_outbox
from app.models import Bike, BikeCheck, CheckIn, OrderStatus, Rider, RiderEvent, Shift
from app.whatsapp.fake import FakeProvider
from tests.conftest import advance, book, make_merchant, make_rider

S = OrderStatus
ADMIN = "+256799999001"
_ids = itertools.count(1)


def kla(stamp: str) -> datetime:
    """'2026-12-01 07:05' in Kampala time, as UTC."""
    return datetime.fromisoformat(stamp).replace(tzinfo=KAMPALA).astimezone(UTC)


# 1 Dec 2026 is in the first fortnight from ROTATION_START (30 Nov): group A rides days.
DAY1 = "2026-12-01"


@pytest.fixture(autouse=True)
def fake_provider():
    provider = FakeProvider()
    messaging.set_provider(provider)
    yield provider
    messaging.set_provider(None)


def _send(session, event):
    take_outbox(session)
    with session.begin_nested():
        router.dispatch(session, event)
    return take_outbox(session)


def _base(sender, at):
    return {"provider_message_id": f"wamid.SH{next(_ids)}", "received_at": at, "phone": sender}


def say(session, sender, words, at):
    return _send(session, TextMessage(text=words, **_base(sender, at)))


def tap(session, sender, button_id, at):
    return _send(session, ButtonReply(button_id=button_id, title="", **_base(sender, at)))


def photo(session, sender, at):
    return _send(session, MediaReceived(kind="image", media_id=f"m{next(_ids)}", **_base(sender, at)))


def body(out, who=None):
    return "\n".join(m.body for m in out if who is None or m.phone == who)


def buttons(out, who):
    return [b for m in out if m.phone == who for b in m.buttons]


def make_bike(session, code="EV-01", plate="UFA123B") -> Bike:
    bike = Bike(code=code, plate=plate)
    session.add(bike)
    session.flush()
    return bike


def rostered(session, bike, group, name="Musa K") -> Rider:
    return make_rider(session, name=name, on_shift=False, bike_id=bike.id, rotation_group=group)


def open_shift(session, rider):
    return shifts.open_shift(session, rider)


_extra_bikes = itertools.count(1)


def go_on(session, rider, at):
    """A shift outside the roster (an *extra* shift), on a company bike the rider has checked over.
    There are no own motorbikes: the rider has a Menions bike or no jobs."""
    tap(session, rider.phone, "r:on", at)  # they've written to us: replies reach them (no bike, so no shift yet)
    started = shifts.start_shift(session, rider, at, "admin")
    bike = make_bike(session, code=f"EV-X{next(_extra_bikes)}", plate=None)
    started.shift.bike_id = bike.id
    session.add(BikeCheck(bike_id=bike.id, rider_id=rider.id, shift_id=started.shift.id, kind="receive", at=at))
    session.flush()
    return started.shift


# --- The roster -------------------------------------------------------------------------------


def test_groups_swap_every_fortnight():
    start = get_settings().rotation_start
    assert shifts.rotation_kind("A", start) == "day" and shifts.rotation_kind("B", start) == "evening"
    assert shifts.rotation_kind("A", start + timedelta(days=13)) == "day"
    assert shifts.rotation_kind("A", start + timedelta(days=14)) == "evening"
    assert shifts.rotation_kind("B", start + timedelta(days=14)) == "day"
    assert shifts.rotation_kind("A", start + timedelta(days=28)) == "day"


def test_slots_follow_the_working_day(session):
    bike = make_bike(session)
    a, b = rostered(session, bike, "A"), rostered(session, bike, "B", name="Okello P")
    day = kla(f"{DAY1} 12:00").astimezone(KAMPALA).date()
    slot_a, slot_b = shifts.slot_for(a, day), shifts.slot_for(b, day)
    assert (slot_a.kind, slot_a.start, slot_a.end) == ("day", kla(f"{DAY1} 07:00"), kla(f"{DAY1} 14:00"))
    assert (slot_b.kind, slot_b.start, slot_b.end) == ("evening", kla(f"{DAY1} 14:00"), kla(f"{DAY1} 21:00"))
    assert shifts.slot_for(make_rider(session), day) is None


# --- Starting a shift by message ----------------------------------------------------------------


def test_a_rostered_rider_arriving_starts_their_shift_with_bike_and_check_in(session):
    bike = make_bike(session)
    rider = rostered(session, bike, "A")
    out = tap(session, rider.phone, "r:here", kla(f"{DAY1} 06:50"))
    shift = open_shift(session, rider)
    assert rider.on_shift and shift.kind == "day" and shift.bike_id == bike.id and shift.late_minutes == 0
    assert shift.start_source == "button"
    text_out = body(out, rider.phone)
    assert "Day shift started at 06:50 on EV-01 (UFA123B)" in text_out
    assert "https://menions.test/c/" in text_out
    assert ("r:notworking", "Not working") in buttons(out, rider.phone)
    assert ("r:bike_ok", "✅ Bike is fine") in buttons(out, rider.phone)
    ci = session.execute(select(CheckIn).where(CheckIn.shift_id == shift.id)).scalar_one()
    assert ci.token in text_out and ci.done_at is None
    kinds = session.execute(select(RiderEvent.kind).where(RiderEvent.rider_id == rider.id)).scalars().all()
    assert "shift_started" in kinds


def test_arriving_after_seven_is_late_but_allowed(session):
    rider = rostered(session, make_bike(session), "A")
    out = tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:22"))
    assert open_shift(session, rider).late_minutes == 22
    assert "22 min late" in body(out)


def test_no_auto_start_outside_the_riders_own_slot(session):
    rider = rostered(session, make_bike(session), "A")  # day rider
    out = tap(session, rider.phone, "r:here", kla(f"{DAY1} 16:00"))
    assert not rider.on_shift and open_shift(session, rider) is None
    assert ("r:on", "Go on shift") in buttons(out, rider.phone)
    # The button still works: an extra shift, without the rostered bike.
    assert "tomorrow at 07:00" in body(out)
    # The button gives neither the bike nor, without one of their own, a shift.
    tap(session, rider.phone, "r:on", kla(f"{DAY1} 16:01"))
    assert open_shift(session, rider) is None
    other = make_rider(session, on_shift=False, name="Okello P")  # no bike: no own motorbikes either
    tap(session, other.phone, "r:on", kla(f"{DAY1} 16:01"))
    assert open_shift(session, other) is None


def test_a_message_never_starts_a_shift(session):
    rider = make_rider(session, on_shift=False)  # not rostered, so no bike
    say(session, rider.phone, "Thank you!", kla(f"{DAY1} 09:00"))
    assert open_shift(session, rider) is None
    tap(session, rider.phone, "r:on", kla(f"{DAY1} 09:01"))  # nor the button, without a bike
    assert open_shift(session, rider) is None
    rostered_rider = rostered(session, make_bike(session), "A")
    out = say(session, rostered_rider.phone, "I'm sick and can't come today", kla(f"{DAY1} 06:41"))
    assert open_shift(session, rostered_rider) is None
    assert [b for b, _ in buttons(out, rostered_rider.phone)] == ["r:here", "r:cant"]



def test_not_working_undoes_the_start_and_isnt_restarted_by_the_next_message(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:05"))
    shift = open_shift(session, rider)
    out = tap(session, rider.phone, "r:notworking", kla(f"{DAY1} 07:06"))
    assert "not counted" in body(out)
    assert shift.end_reason == "not_working" and shift.ended_at == shift.started_at and not rider.on_shift
    say(session, rider.phone, "thanks", kla(f"{DAY1} 07:30"))
    assert open_shift(session, rider) is None
    tap(session, rider.phone, "r:on", kla(f"{DAY1} 08:00"))
    assert open_shift(session, rider).kind == "day"  # back in their slot, with the bike


def test_messages_keep_the_shift_active(session):
    rider = make_rider(session, on_shift=False)
    go_on(session, rider, kla(f"{DAY1} 09:00"))
    say(session, rider.phone, "menu", kla(f"{DAY1} 10:30"))
    assert open_shift(session, rider).last_activity_at == kla(f"{DAY1} 10:30")


# --- GPS check-in -----------------------------------------------------------------------------


def _start(session, rider, at):
    if rider.rotation_group:
        tap(session, rider.phone, "r:here", at)
    else:
        go_on(session, rider, at)
    shift = open_shift(session, rider)
    return shift, session.execute(select(CheckIn).where(CheckIn.shift_id == shift.id)).scalar_one()


def test_the_check_in_page_records_the_position_once(session, client, fake_provider, monkeypatch):
    rider = make_rider(session, on_shift=False)
    now = kla(f"{DAY1} 09:00")
    shift, ci = _start(session, rider, now)
    monkeypatch.setattr("app.checkin.utcnow", lambda: now + timedelta(minutes=2))
    page = client.get(f"/c/{ci.token}")
    assert (
        page.status_code == 200 and "Check in now" in page.text and page.headers["cache-control"].startswith("private")
    )
    reply = client.post(f"/c/{ci.token}", json={"lat": 0.3136, "lng": 32.5811, "accuracy": 12.4})
    assert reply.json() == {"ok": True}
    assert (ci.lat, ci.lng, ci.accuracy_m) == (0.3136, 32.5811, 12.4) and ci.done_at is not None
    assert any("Checked in at 09:02" in m.payload.get("text", "") for m in fake_provider.sent)
    assert shifts.checked_in(session, rider, shift, now)
    assert client.post(f"/c/{ci.token}", json={"lat": 1, "lng": 32}).status_code == 409
    assert "already checked in" in client.get(f"/c/{ci.token}").text
    assert client.get("/c/not-a-token").status_code == 404


def test_an_expired_or_nonsense_check_in_is_refused(session, client, monkeypatch):
    rider = make_rider(session, on_shift=False)
    now = kla(f"{DAY1} 09:00")
    _, ci = _start(session, rider, now)
    assert client.post(f"/c/{ci.token}", json={"lat": 95, "lng": 32}).status_code == 409
    monkeypatch.setattr("app.checkin.utcnow", lambda: now + timedelta(hours=4))
    assert client.post(f"/c/{ci.token}", json={"lat": 0.3, "lng": 32.5}).json()["error"] == "expired"
    assert "expired" in client.get(f"/c/{ci.token}").text


def test_strict_mode_offers_jobs_only_after_check_in(session, monkeypatch):
    monkeypatch.setattr(get_settings(), "checkin_mode", "strict")
    now = kla(f"{DAY1} 09:00")
    monkeypatch.setattr("app.bots.effects.utcnow", lambda: now)
    rider = make_rider(session, on_shift=False)
    shift, ci = _start(session, rider, now)
    assert not shifts.can_get_offers(session, rider, now)
    order = book(session, make_merchant(session))
    order.drop_lat, order.drop_lng = 0.3136, 32.5811
    customer = order.customer_phone
    out = _send(session, __import__("app.events", fromlist=["LocationShared"]).LocationShared(
        lat=0.3136, lng=32.5811, **_base(customer, now)))  # fmt: skip
    assert not [m for m in out if m.phone == rider.phone and "acc:" in str(m.buttons)]
    assert "Check in first" in body(tap(session, rider.phone, "r:open", now))
    shifts.record_check_in(session, ci, 0.31, 32.58, 10, now)
    assert shifts.can_get_offers(session, rider, now)
    # An admin can excuse a rider for the day.
    other = make_rider(session, on_shift=False, name="Okello P")
    _start(session, other, now)
    assert not shifts.can_get_offers(session, other, now)
    say(session, ADMIN, f"/checkin waive {other.phone}", now)
    assert shifts.can_get_offers(session, other, now)


def test_no_new_offers_in_the_last_half_hour_of_a_rostered_shift(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    assert not shifts.can_get_offers(session, rider, kla(f"{DAY1} 07:01"))  # check the bike first
    tap(session, rider.phone, "r:bike_ok", kla(f"{DAY1} 07:02"))
    assert shifts.can_get_offers(session, rider, kla(f"{DAY1} 13:29"))
    assert not shifts.can_get_offers(session, rider, kla(f"{DAY1} 13:31"))


# --- Bikes ------------------------------------------------------------------------------------


def test_handing_back_the_bike_and_the_next_rider_reporting_a_problem(session):
    bike = make_bike(session)
    morning, evening = rostered(session, bike, "A"), rostered(session, bike, "B", name="Okello P")
    tap(session, morning.phone, "r:here", kla(f"{DAY1} 07:00"))
    tap(session, morning.phone, "r:bike_ok", kla(f"{DAY1} 07:01"))
    shift = open_shift(session, morning)
    assert shifts.received(session, shift)

    out = tap(session, morning.phone, "r:off", kla(f"{DAY1} 14:00"))
    assert "Send photos of the bike" in body(out) and morning.on_shift
    photo(session, morning.phone, kla(f"{DAY1} 14:01"))
    assert "at least 2" in body(tap(session, morning.phone, "r:photos_done", kla(f"{DAY1} 14:01")))
    photo(session, morning.phone, kla(f"{DAY1} 14:02"))
    out = tap(session, morning.phone, "r:photos_done", kla(f"{DAY1} 14:02"))
    assert "battery" in body(out)
    assert "0 to 100" in body(say(session, morning.phone, "full", kla(f"{DAY1} 14:03")))
    out = say(session, morning.phone, "45%", kla(f"{DAY1} 14:03"))
    assert "EV-01 (UFA123B) handed back" in body(out, morning.phone)
    assert "battery 45%, 2 photos" in body(out, ADMIN)
    assert shift.end_reason == "handover" and not morning.on_shift
    ret = session.execute(select(BikeCheck).where(BikeCheck.kind == "return")).scalar_one()
    assert ret.battery_pct == 45 and ret.shift_id == shift.id

    out = tap(session, evening.phone, "r:here", kla(f"{DAY1} 14:05"))
    assert "Last handed back by Musa K at 14:03, battery 45%" in body(out)
    tap(session, evening.phone, "r:bike_bad", kla(f"{DAY1} 14:06"))
    photo(session, evening.phone, kla(f"{DAY1} 14:06"))
    out = say(session, evening.phone, "Left mirror broken", kla(f"{DAY1} 14:07"))
    assert '"Left mirror broken" (1 photo(s)). Last handed back by Musa K' in body(out, ADMIN)
    got = session.execute(
        select(BikeCheck).where(BikeCheck.kind == "receive", BikeCheck.rider_id == evening.id)
    ).scalar_one()
    assert not got.ok and got.after_check_id == ret.id


def test_no_going_off_shift_with_jobs_in_progress(session):
    rider = make_rider(session, on_shift=False)
    go_on(session, rider, kla(f"{DAY1} 09:00"))
    advance(session, book(session, make_merchant(session)), rider, S.PICKED_UP)
    assert "in progress" in body(tap(session, rider.phone, "r:off", kla(f"{DAY1} 10:00")))
    assert "in progress" in body(tap(session, rider.phone, "r:notworking", kla(f"{DAY1} 10:00")))
    assert rider.on_shift and open_shift(session, rider) is not None


# --- The worker's watch -----------------------------------------------------------------------


def test_reminder_last_call_then_no_show_at_the_collection_deadline(session):
    rider = rostered(session, make_bike(session), "A")
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 06:40"))
    out = take_outbox(session)
    assert "starts at 07:00. Collect EV-01 (UFA123B) by 08:30" in body(out, rider.phone)
    ((template, values),) = [m.template for m in out if m.template]
    assert template.name == "menions_shift_today" and values == ["day", "07:00-14:00", "EV-01 (UFA123B)", "08:30"]
    shifts.watch(session, kla(f"{DAY1} 06:45"))
    shifts.watch(session, kla(f"{DAY1} 07:20"))  # late, but no alert yet: they have until 08:30
    assert take_outbox(session) == []
    shifts.watch(session, kla(f"{DAY1} 08:00"))
    assert "The latest to collect EV-01 (UFA123B) is 08:30" in body(take_outbox(session), rider.phone)
    shifts.watch(session, kla(f"{DAY1} 08:29"))
    assert take_outbox(session) == []
    shifts.watch(session, kla(f"{DAY1} 08:30"))
    out = body(take_outbox(session), ADMIN)
    assert "No-show: Musa K didn't collect EV-01 (UFA123B) for the day shift by 08:30" in out
    assert f"/startshift 0{rider.phone[4:]}" in out
    shifts.watch(session, kla(f"{DAY1} 09:00"))
    assert body(take_outbox(session), ADMIN) == ""
    assert "no-show" in body(say(session, ADMIN, f"/shifts {DAY1}", kla(f"{DAY1} 09:01")), ADMIN)


def test_the_evening_deadline_is_half_past_three(session):
    rider = rostered(session, make_bike(session), "B")
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 15:29"))
    assert "is 15:30" in body(take_outbox(session), rider.phone)
    shifts.watch(session, kla(f"{DAY1} 15:30"))
    assert "for the evening shift by 15:30" in body(take_outbox(session), ADMIN)


def test_up_to_the_deadline_a_message_starts_the_shift_late(session):
    rider = rostered(session, make_bike(session), "A")
    out = tap(session, rider.phone, "r:here", kla(f"{DAY1} 08:29"))
    shift = open_shift(session, rider)
    assert shift.kind == "day" and shift.bike_id and shift.late_minutes == 89 and "89 min late" in body(out)


def test_after_the_deadline_only_the_office_can_start_the_shift(session):
    bike = make_bike(session)
    rider = rostered(session, bike, "A")
    out = tap(session, rider.phone, "r:here", kla(f"{DAY1} 08:31"))
    assert "latest to collect EV-01 (UFA123B) for your day shift was 08:30" in body(out, rider.phone)
    assert open_shift(session, rider) is None and not rider.on_shift
    assert "Call the office" in body(tap(session, rider.phone, "r:on", kla(f"{DAY1} 08:32")))
    assert open_shift(session, rider) is None
    out = say(session, ADMIN, f"/startshift {rider.phone}", kla(f"{DAY1} 08:40"))
    assert "Started Musa K's day shift on EV-01 (UFA123B), 100 min late." in body(out, ADMIN)
    assert "Day shift started at 08:40" in body(out, rider.phone)
    shift = open_shift(session, rider)
    assert shift.bike_id == bike.id and shift.start_source == "admin"
    assert "already on shift" in body(say(session, ADMIN, f"/startshift {rider.phone}", kla(f"{DAY1} 08:41")))


def test_a_rider_who_collected_the_bike_can_restart_after_the_deadline(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    shifts.end_shift(session, rider, open_shift(session, rider), kla(f"{DAY1} 09:00"), "idle", actor="system")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 10:00"))
    shift = open_shift(session, rider)
    assert shift.kind == "day" and shift.bike_id is not None


def test_not_working_then_coming_back_after_the_deadline_needs_the_office(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:05"))
    tap(session, rider.phone, "r:notworking", kla(f"{DAY1} 07:06"))
    assert "Call the office" in body(tap(session, rider.phone, "r:on", kla(f"{DAY1} 10:30")))
    assert "Call the office" in body(tap(session, rider.phone, "r:here", kla(f"{DAY1} 10:31")))
    assert open_shift(session, rider) is None
    # Before the deadline the button still works.
    other = rostered(session, make_bike(session, code="EV-02", plate="UFB456C"), "A", name="Okello P")
    tap(session, other.phone, "r:here", kla(f"{DAY1} 07:05"))
    tap(session, other.phone, "r:notworking", kla(f"{DAY1} 07:06"))
    tap(session, other.phone, "r:on", kla(f"{DAY1} 08:00"))
    assert open_shift(session, other).bike_id is not None


def test_a_rider_who_handed_the_bike_back_cant_take_it_again_after_the_deadline(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    tap(session, rider.phone, "r:off", kla(f"{DAY1} 11:00"))
    photo(session, rider.phone, kla(f"{DAY1} 11:01"))
    photo(session, rider.phone, kla(f"{DAY1} 11:01"))
    tap(session, rider.phone, "r:photos_done", kla(f"{DAY1} 11:02"))
    say(session, rider.phone, "60", kla(f"{DAY1} 11:02"))
    assert "Call the office" in body(tap(session, rider.phone, "r:on", kla(f"{DAY1} 12:00")))


def test_a_rostered_shift_is_not_idle_before_its_end(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    shift = open_shift(session, rider)
    shifts.watch(session, kla(f"{DAY1} 12:00"))  # 5 hours quiet, still within 07:00-14:00
    assert shift.ended_at is None


def test_idle_shifts_close_at_the_last_activity(session):
    rider = make_rider(session, on_shift=False)
    go_on(session, rider, kla(f"{DAY1} 09:00"))
    shift = open_shift(session, rider)
    shifts.watch(session, kla(f"{DAY1} 10:30"))
    assert shift.ended_at is None
    shifts.watch(session, kla(f"{DAY1} 11:01"))
    assert shift.end_reason == "idle" and shift.ended_at == kla(f"{DAY1} 09:00") and not rider.on_shift


def test_shifts_left_open_close_after_the_working_day(session):
    rider = make_rider(session, on_shift=False)
    go_on(session, rider, kla(f"{DAY1} 20:00"))
    say(session, rider.phone, "menu", kla(f"{DAY1} 20:50"))
    shift = open_shift(session, rider)
    shifts.watch(session, kla(f"{DAY1} 21:01"))
    assert shift.end_reason == "day_end" and shift.ended_at == kla(f"{DAY1} 20:50")
    # A shift deliberately started in quiet hours is left alone until it goes idle.
    go_on(session, rider, kla(f"{DAY1} 21:30"))
    shifts.watch(session, kla(f"{DAY1} 22:00"))
    assert open_shift(session, rider) is not None


def test_check_in_reminder_and_bike_return_nudge(session):
    bike = make_bike(session)
    rider = rostered(session, bike, "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 07:06"))
    assert "Reminder: 📍 Check in" in body(take_outbox(session), rider.phone)
    shifts.watch(session, kla(f"{DAY1} 07:10"))
    assert "Reminder" not in body(take_outbox(session), rider.phone)
    say(session, rider.phone, "still here", kla(f"{DAY1} 14:10"))
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 14:16"))
    out = take_outbox(session)
    assert ("r:off", "Hand over bike") in buttons(out, rider.phone)
    assert "hasn't handed back EV-01" in body(out, ADMIN)


def test_ending_a_bike_shift_without_handover_alerts_the_office(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    out = say(session, ADMIN, f"/endshift {rider.phone}", kla(f"{DAY1} 09:00"))
    assert "isn't recorded as handed back: if it's at the office, /bike back EV-01" in body(out, ADMIN)
    assert not rider.on_shift
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 09:15"))  # the ladder counts from when the office ended it
    assert "hasn't handed back EV-01 (UFA123B) yet (due back 09:15)" in body(take_outbox(session), ADMIN)


# --- Admin commands ----------------------------------------------------------------------------


def test_bikes_and_the_roster(session):
    now = kla(f"{DAY1} 10:00")
    assert "Bike EV-01 saved" in body(say(session, ADMIN, "/bike add ev-01 UFA123B", now))
    a, b = make_rider(session, on_shift=False), make_rider(session, on_shift=False, name="Okello P")
    out = say(session, ADMIN, f"/roster {a.phone} EV-01 A", now)
    assert "Today: day shift" in body(out, ADMIN) and "day shift (07:00-14:00)" in body(out, a.phone)
    assert "already has EV-01 in group A" in body(say(session, ADMIN, f"/roster {b.phone} EV-01 A", now))
    say(session, ADMIN, f"/roster {b.phone} EV-01 B", now)
    listing = body(say(session, ADMIN, "/roster", now), ADMIN)
    assert "Day 07:00-14:00 · EV-01 (UFA123B) · Musa K" in listing
    assert "Evening 14:00-21:00 · EV-01 (UFA123B) · Okello P" in listing
    assert "From Mon 14 Dec: Musa K → evening, Okello P → day" in listing
    assert "Musa K (A), Okello P (B)" in body(say(session, ADMIN, "/bikes", now))
    say(session, ADMIN, f"/roster {a.phone} off", now)
    assert a.rotation_group is None and a.bike_id is None


def test_the_shifts_report(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:12"))
    advance(session, book(session, make_merchant(session)), rider, S.DELIVERED, at=kla(f"{DAY1} 09:00"))
    report = body(say(session, ADMIN, "/shifts", kla(f"{DAY1} 10:00")), ADMIN)
    assert "Musa K · day · EV-01 (UFA123B)" in report
    assert "07:12-now (2.8 h) · 12 min late" in report
    assert "check-in ❌ · 1 delivered" in report and "❔ not confirmed" in report


def test_rider_events_are_append_only(session):
    rider = make_rider(session, on_shift=False)
    go_on(session, rider, kla(f"{DAY1} 09:00"))
    with pytest.raises(DBAPIError), session.begin_nested():
        session.execute(text("UPDATE rider_events SET kind = 'x'"))


# --- Privacy ----------------------------------------------------------------------------------


def test_exact_check_in_locations_are_rounded_after_two_weeks_and_deleted_on_request(session):
    rider = make_rider(session, on_shift=False)
    now = kla(f"{DAY1} 09:00")
    _, ci = _start(session, rider, now)
    shifts.record_check_in(session, ci, 0.313612, 32.581144, 8, now)
    privacy.purge_old_data(session, now + timedelta(days=13))
    session.refresh(ci)
    assert ci.lat == 0.313612
    assert privacy.purge_old_data(session, now + timedelta(days=15))["check_ins"] == 1
    session.refresh(ci)
    assert (ci.lat, ci.lng, ci.accuracy_m) == (0.31, 32.58, None)
    assert privacy.purge_old_data(session, now + timedelta(days=16))["check_ins"] == 0
    assert "Shifts: 1; check-in locations: 1" in privacy.describe(session, rider.phone)
    tap(session, rider.phone, "r:off", now + timedelta(days=16))
    result = privacy.forget(session, rider.phone, now + timedelta(days=16))
    session.refresh(ci)
    assert "1 check-in location(s) deleted" in result and ci.lat is None


def test_an_evening_bike_can_be_handed_back_after_the_shift_closed_at_nine(session):
    rider = rostered(session, make_bike(session), "B")  # evening rider
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 14:00"))
    say(session, rider.phone, "on my way back", kla(f"{DAY1} 20:55"))
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 21:01"))
    assert not rider.on_shift  # closed at 21:00; the bike is still with them
    tap(session, rider.phone, "r:off", kla(f"{DAY1} 21:10"))
    photo(session, rider.phone, kla(f"{DAY1} 21:11"))
    photo(session, rider.phone, kla(f"{DAY1} 21:11"))
    tap(session, rider.phone, "r:photos_done", kla(f"{DAY1} 21:12"))
    out = say(session, rider.phone, "30", kla(f"{DAY1} 21:12"))
    assert "handed back by Musa K at 21:12: battery 30%" in body(out, ADMIN)
    assert session.execute(select(BikeCheck).where(BikeCheck.kind == "return")).scalar_one().battery_pct == 30


def test_not_working_in_a_rostered_slot_tells_the_office(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    out = tap(session, rider.phone, "r:notworking", kla(f"{DAY1} 07:01"))
    assert "tapped *Not working* for their day shift: EV-01 (UFA123B) has no rider" in body(out, ADMIN)


# --- A bike that isn't handed back ------------------------------------------------------------


def _with_guarantor(rider):
    rider.national_id, rider.permit_number = "CM90001234ABCD", "DL1234567"
    rider.home_area, rider.guarantor_name, rider.guarantor_phone = "Kisugu, Makindye", "Nakato Sarah", "+256701234567"


def test_the_escalation_ladder_for_a_bike_not_handed_back(session, client, monkeypatch):
    monkeypatch.setattr(get_settings(), "spiro_emergency_phone", "0800 123 456")
    bike = make_bike(session)
    bike.spiro_id = "SPR-UG-0042"
    rider = rostered(session, bike, "A")
    _with_guarantor(rider)
    _, ci = _start(session, rider, kla(f"{DAY1} 07:00"))
    shifts.record_check_in(session, ci, 0.3136, 32.5811, 9, kla(f"{DAY1} 07:02"))
    say(session, rider.phone, "going out", kla(f"{DAY1} 13:50"))
    take_outbox(session)

    shifts.watch(session, kla(f"{DAY1} 14:14"))
    assert take_outbox(session) == []
    shifts.watch(session, kla(f"{DAY1} 14:15"))
    out = take_outbox(session)
    assert ("r:off", "Hand over bike") in buttons(out, rider.phone)
    assert "hasn't handed back EV-01 (UFA123B) yet (due back 14:15)" in body(out, ADMIN)
    shifts.watch(session, kla(f"{DAY1} 14:30"))
    out = body(take_outbox(session), ADMIN)
    assert "15 min late back. Call Musa K now" in out and "guarantor Nakato Sarah, 0701 234567" in out
    shifts.watch(session, kla(f"{DAY1} 14:45"))
    assert take_outbox(session) == []
    shifts.watch(session, kla(f"{DAY1} 15:00"))
    report = body(take_outbox(session), ADMIN)
    assert "POSSIBLY MISSING: not handed back 45 min after it was due (14:15; the shift ended 14:00)" in report
    assert "NIN CM90001234ABCD" in report and "Lives in: Kisugu, Makindye" in report
    assert "Last check-in: 07:02 at https://maps.google.com/?q=0.3136,32.5811" in report
    assert "Call Spiro on 0800 123 456 to locate and lock it: Spiro bike ID SPR-UG-0042" in report
    shifts.watch(session, kla(f"{DAY1} 16:00"))  # idle for 2 h now: the shift closes, the alerts don't repeat
    assert body(take_outbox(session), ADMIN) == ""
    assert "NOT HANDED BACK by Musa K" in body(say(session, ADMIN, "/bikes", kla(f"{DAY1} 16:01")), ADMIN)

    out = say(session, ADMIN, "/bike back EV-01 20", kla(f"{DAY1} 16:30"))
    assert "recorded as back at the office (from Musa K)" in body(out, ADMIN)
    assert not rider.on_shift and shifts.holder(session, bike.id) is None
    assert "at the office (handed back" in body(say(session, ADMIN, "/bikes", kla(f"{DAY1} 16:31")), ADMIN)
    assert "already recorded as at the office" in body(say(session, ADMIN, "/bike back EV-01", kla(f"{DAY1} 16:32")))


def test_the_ladder_waits_while_the_rider_is_still_delivering(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    order = advance(session, book(session, make_merchant(session)), rider, S.PICKED_UP, at=kla(f"{DAY1} 13:20"))
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 14:15"))  # still delivering at the end of the shift: leeway
    out = take_outbox(session)
    assert f"Finish {order.code}, then bring EV-01 (UFA123B) back to the office within 1 hour" in body(out, rider.phone)
    assert f"still delivering {order.code} after their shift" in body(out, ADMIN)
    shifts.watch(session, kla(f"{DAY1} 15:30"))
    assert take_outbox(session) == []
    advance(session, order, rider, S.DELIVERED, at=kla(f"{DAY1} 15:40"))  # the customer's code
    shifts.watch(session, kla(f"{DAY1} 16:39"))
    assert "handed back" not in body(take_outbox(session))
    shifts.watch(session, kla(f"{DAY1} 16:40"))  # an hour after the delivery
    assert "yet (due back 16:40)" in body(take_outbox(session), ADMIN)
    shifts.watch(session, kla(f"{DAY1} 17:25"))
    out = body(take_outbox(session), ADMIN)
    assert "45 min after it was due (16:40; the shift ended 14:00)" in out


def test_the_next_rider_is_warned_when_the_bike_was_never_handed_back(session):
    bike = make_bike(session)
    morning, evening = rostered(session, bike, "A"), rostered(session, bike, "B", name="Okello P")
    tap(session, morning.phone, "r:here", kla(f"{DAY1} 07:00"))
    out = tap(session, evening.phone, "r:here", kla(f"{DAY1} 14:00"))
    assert "hasn't been handed back by Musa K yet" in body(out, evening.phone)
    assert ("r:bike_ok", "✅ Bike is fine") not in buttons(out, evening.phone)
    assert "Okello P is starting their evening shift but EV-01 (UFA123B) is still with Musa K" in body(out, ADMIN)
    # The bike is still with Musa, not with Okello who is waiting for it.
    assert "with Musa K, shift over" in body(say(session, ADMIN, "/bikes", kla(f"{DAY1} 14:01")), ADMIN)


def test_spiro_id_is_kept_on_the_bike(session):
    now = kla(f"{DAY1} 10:00")
    assert "Add its Spiro ID" in body(say(session, ADMIN, "/bike add EV-03 UFC789D", now))
    say(session, ADMIN, "/bike add EV-03 UFC789D SPR-UG-0099", now)
    bike = session.execute(select(Bike).where(Bike.code == "EV-03")).scalar_one()
    assert bike.spiro_id == "SPR-UG-0099"
    assert "Spiro SPR-UG-0099" in body(say(session, ADMIN, "/bikes", now))


# --- Review fixes ------------------------------------------------------------------------------


def test_a_shift_the_system_closes_is_overdue_from_its_scheduled_end_not_the_last_message(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    say(session, rider.phone, "waiting at the office", kla(f"{DAY1} 11:30"))
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 14:00"))  # idle-closed now, dated 11:30
    assert not rider.on_shift
    out = body(take_outbox(session), ADMIN)
    assert "POSSIBLY MISSING" not in out and "Call Musa K" not in out
    shifts.watch(session, kla(f"{DAY1} 14:15"))
    out = body(take_outbox(session), ADMIN)
    assert "hasn't handed back EV-01 (UFA123B) yet (due back 14:15)" in out and "POSSIBLY MISSING" not in out


def test_an_extra_shift_becomes_the_rostered_one_on_arrival(session):
    bike = make_bike(session)
    rider = rostered(session, bike, "B")  # evening rider with an extra shift (no bike) left open
    shifts.start_shift(session, rider, kla(f"{DAY1} 09:00"), "admin")
    assert open_shift(session, rider).kind == "extra"
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 13:00"))
    assert ("r:here", "I'm at the office") in buttons(take_outbox(session), rider.phone)
    say(session, rider.phone, "on my way", kla(f"{DAY1} 13:20"))
    assert open_shift(session, rider) is None or open_shift(session, rider).kind == "extra"
    out = tap(session, rider.phone, "r:here", kla(f"{DAY1} 13:40"))
    shift = open_shift(session, rider)
    assert shift.kind == "evening" and shift.bike_id == bike.id
    assert "Evening shift started at 13:40 on EV-01" in body(out, rider.phone)


def test_strict_mode_can_t_be_bypassed_by_listing_or_accepting_jobs(session, monkeypatch):
    monkeypatch.setattr(get_settings(), "checkin_mode", "strict")
    rider = make_rider(session, on_shift=False)
    order = book(session, make_merchant(session))
    advance(session, order, rider, S.READY)
    out = tap(session, rider.phone, "r:open", kla(f"{DAY1} 22:00"))  # quiet hours: no auto-start
    assert "Go on shift* and check in first" in body(out)
    out = tap(session, rider.phone, f"acc:{order.id}", kla(f"{DAY1} 22:01"))
    assert "check in first" in body(out) and order.status == S.READY


def test_strict_mode_reissues_an_expired_check_in_link(session, monkeypatch):
    monkeypatch.setattr(get_settings(), "checkin_mode", "strict")
    rider = make_rider(session, on_shift=False)
    _start(session, rider, kla(f"{DAY1} 07:30"))
    assert "https://menions.test/c/" not in body(tap(session, rider.phone, "r:on", kla(f"{DAY1} 08:00")))
    out = say(session, rider.phone, "the link expired", kla(f"{DAY1} 11:00"))
    assert "📍 Check in" in body(out)
    links = session.execute(select(CheckIn).where(CheckIn.rider_id == rider.id)).scalars().all()
    assert len(links) == 2
    legacy = make_rider(session, name="Okello P")  # on shift from before check-ins existed
    assert "📍 Check in" in body(tap(session, legacy.phone, "r:on", kla(f"{DAY1} 09:00")))


def test_not_working_only_undoes_a_fresh_start(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    out = tap(session, rider.phone, "r:notworking", kla(f"{DAY1} 07:20"))
    assert "can't be undone" in body(out) and open_shift(session, rider) is not None
    other = rostered(session, make_bike(session, code="EV-02", plate="UFB456C"), "A", name="Okello P")
    tap(session, other.phone, "r:here", kla(f"{DAY1} 07:00"))
    tap(session, other.phone, "r:bike_ok", kla(f"{DAY1} 07:02"))
    assert "can't be undone" in body(tap(session, other.phone, "r:notworking", kla(f"{DAY1} 07:05")))


def test_a_stuck_delivery_pauses_the_bike_alerts_for_two_hours_at_most(session):
    rider = rostered(session, make_bike(session), "B")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 14:00"))
    order = advance(session, book(session, make_merchant(session)), rider, S.PICKED_UP, at=kla(f"{DAY1} 20:20"))
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 22:00"))
    assert "handed back" not in body(take_outbox(session), ADMIN)
    shifts.watch(session, kla(f"{DAY1} 23:00"))
    out = body(take_outbox(session), ADMIN)
    assert "POSSIBLY MISSING" in out and f"still shows {order.code} in progress" in out


# --- After a delivery ---------------------------------------------------------------------------


def _deliver_by_bot(session, rider, order, at):
    """Pickup and delivery through the rider bot, as the rider would."""
    tap(session, rider.phone, f"pu:{order.id}", at)
    photo(session, rider.phone, at)
    photo(session, rider.phone, at)
    tap(session, rider.phone, "r:parcel_done", at)
    tap(session, rider.phone, f"dl:{order.id}", at)
    photo(session, rider.phone, at)
    return say(session, rider.phone, order.drop_code, at)


def test_after_a_delivery_the_rider_is_offered_the_nearest_waiting_job(session):
    from app.models import Merchant

    rider = make_rider(session, on_shift=False)
    go_on(session, rider, kla(f"{DAY1} 09:00"))
    near = make_merchant(session, shop_name="Near Shop", pickup_lat=0.3140, pickup_lng=32.5815)
    far = make_merchant(session, shop_name="Far Shop", pickup_lat=0.4000, pickup_lng=32.7000)
    first = advance(session, book(session, near), rider, S.ASSIGNED, at=kla(f"{DAY1} 09:05"))
    first.drop_lat, first.drop_lng = 0.3136, 32.5811
    far_job = advance(session, book(session, far), rider, S.READY, at=kla(f"{DAY1} 09:06"))
    near_job = advance(session, book(session, near), rider, S.READY, at=kla(f"{DAY1} 09:07"))
    assert isinstance(near, Merchant) and far_job.id < near_job.id
    out = _deliver_by_bot(session, rider, first, kla(f"{DAY1} 09:30"))
    assert "delivered. Well done" in body(out, rider.phone)
    assert f"Next job nearby: {near_job.code}" in body(out, rider.phone)
    assert (f"acc:{near_job.id}", "Accept job") in buttons(out, rider.phone)


def test_no_next_job_in_the_last_half_hour_but_a_reminder_to_bring_the_bike(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    order = advance(session, book(session, make_merchant(session)), rider, S.ASSIGNED, at=kla(f"{DAY1} 13:00"))
    advance(session, book(session, make_merchant(session)), rider, S.READY, at=kla(f"{DAY1} 13:01"))
    out = _deliver_by_bot(session, rider, order, kla(f"{DAY1} 13:40"))
    assert "That was your last job" in body(out, rider.phone)
    assert "Bring EV-01 (UFA123B) back to the office at 14:00" in body(out, rider.phone)
    assert "Next job" not in body(out, rider.phone)


def test_a_delivery_finished_after_the_shift_tells_the_rider_when_the_bike_is_due(session):
    rider = rostered(session, make_bike(session), "A")
    tap(session, rider.phone, "r:here", kla(f"{DAY1} 07:00"))
    order = advance(session, book(session, make_merchant(session)), rider, S.ASSIGNED, at=kla(f"{DAY1} 13:25"))
    out = _deliver_by_bot(session, rider, order, kla(f"{DAY1} 14:20"))
    assert "Your shift ended at 14:00. Please bring EV-01 (UFA123B) back to the office by *15:20*" in body(
        out, rider.phone
    )
    assert "with Musa K, shift over, due back by 15:20" in body(say(session, ADMIN, "/bikes", kla(f"{DAY1} 14:30")))


# --- The next rider while the bike is still out ----------------------------------------------------


def _day_rider_still_out(session):
    """Musa (day) is still delivering at 14:00; Okello (evening) arrives for EV-01."""
    bike = make_bike(session)
    musa, okello = rostered(session, bike, "A"), rostered(session, bike, "B", name="Okello P")
    tap(session, musa.phone, "r:here", kla(f"{DAY1} 07:00"))
    tap(session, musa.phone, "r:bike_ok", kla(f"{DAY1} 07:01"))
    order = advance(session, book(session, make_merchant(session)), musa, S.PICKED_UP, at=kla(f"{DAY1} 13:20"))
    return bike, musa, okello, order


def test_the_next_rider_is_on_hold_without_offers_until_the_bike_is_back_and_checked(session, monkeypatch):
    bike, musa, okello, order = _day_rider_still_out(session)
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 13:30"))
    assert "Collect EV-01 (UFA123B) by 15:30" in body(take_outbox(session), okello.phone)  # the usual reminder

    out = tap(session, okello.phone, "r:here", kla(f"{DAY1} 14:00"))
    shift = open_shift(session, okello)
    assert shift.kind == "evening" and shift.late_minutes == 0  # on time
    assert "job offers start once you have the bike" in body(out, okello.phone)
    assert not shifts.can_get_offers(session, okello, kla(f"{DAY1} 14:05"))
    assert "Waiting for EV-01 (UFA123B) to be handed back" in body(
        tap(session, okello.phone, "r:open", kla(f"{DAY1} 14:05"))
    )
    assert "Waiting for" in body(tap(session, okello.phone, "r:bike_ok", kla(f"{DAY1} 14:06")))  # can't confirm yet

    # Musa delivers at 15:00, hands the bike back at 15:40: Okello is told and checks it.
    advance(session, order, musa, S.DELIVERED, at=kla(f"{DAY1} 15:00"))
    tap(session, musa.phone, "r:off", kla(f"{DAY1} 15:38"))
    photo(session, musa.phone, kla(f"{DAY1} 15:39"))
    photo(session, musa.phone, kla(f"{DAY1} 15:39"))
    tap(session, musa.phone, "r:photos_done", kla(f"{DAY1} 15:40"))
    out = say(session, musa.phone, "45", kla(f"{DAY1} 15:40"))
    assert "It's back. 🛵 Your bike this shift" in body(out, okello.phone)
    assert "Last handed back by Musa K at 15:40, battery 45%" in body(out, okello.phone)
    assert ("r:bike_ok", "✅ Bike is fine") in buttons(out, okello.phone)
    assert not shifts.can_get_offers(session, okello, kla(f"{DAY1} 15:41"))  # check it first
    tap(session, okello.phone, "r:bike_ok", kla(f"{DAY1} 15:42"))
    assert shifts.can_get_offers(session, okello, kla(f"{DAY1} 15:43"))
    # And no no-show anywhere.
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 15:45"))
    assert "No-show" not in body(take_outbox(session), ADMIN)


def test_the_collection_deadline_waits_for_the_bike(session):
    bike, musa, okello, order = _day_rider_still_out(session)
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 15:31"))  # usual deadline passed, but the bike is still out
    out = take_outbox(session)
    assert "No-show" not in body(out, ADMIN) and "latest to collect" not in body(out, okello.phone)
    advance(session, order, musa, S.DELIVERED, at=kla(f"{DAY1} 15:50"))
    say(session, ADMIN, "/bike back EV-01 40", kla(f"{DAY1} 16:00"))  # the office records it
    shifts.watch(session, kla(f"{DAY1} 17:00"))
    assert "latest to collect EV-01 (UFA123B) is 17:30" in body(take_outbox(session), okello.phone)
    shifts.watch(session, kla(f"{DAY1} 17:30"))
    assert "didn't collect EV-01 (UFA123B) for the evening shift by 17:30" in body(take_outbox(session), ADMIN)


def test_coming_late_because_the_bike_was_out_isnt_refused(session):
    bike, musa, okello, order = _day_rider_still_out(session)
    advance(session, order, musa, S.DELIVERED, at=kla(f"{DAY1} 15:30"))
    say(session, ADMIN, "/bike back EV-01 40", kla(f"{DAY1} 15:45"))
    out = tap(session, okello.phone, "r:here", kla(f"{DAY1} 16:30"))  # after 15:30, before 17:15
    shift = open_shift(session, okello)
    assert shift is not None and shift.bike_id == bike.id
    assert shift.late_minutes == 45  # counted from 15:45, when the bike was back
    assert ("r:bike_ok", "✅ Bike is fine") in buttons(out, okello.phone)


# --- Second review: the waiting rider never holds the bike ------------------------------------------


def test_the_office_recording_the_bike_back_credits_the_rider_who_had_it(session):
    bike, musa, okello, order = _day_rider_still_out(session)
    tap(session, okello.phone, "r:here", kla(f"{DAY1} 14:00"))
    advance(session, order, musa, S.DELIVERED, at=kla(f"{DAY1} 15:30"))
    out = say(session, ADMIN, "/bike back EV-01 40", kla(f"{DAY1} 15:45"))
    assert "recorded as back at the office (from Musa K)" in body(out, ADMIN)
    ret = session.execute(select(BikeCheck).where(BikeCheck.kind == "return")).scalar_one()
    assert ret.rider_id == musa.id
    assert open_shift(session, okello) is not None  # Okello's shift carries on
    assert "Last handed back by Musa K at 15:45, battery 40%" in body(out, okello.phone)


def test_the_alerts_follow_the_rider_who_has_the_bike_not_the_one_waiting(session):
    bike, musa, okello, order = _day_rider_still_out(session)
    tap(session, okello.phone, "r:here", kla(f"{DAY1} 14:00"))
    take_outbox(session)
    shifts.watch(session, kla(f"{DAY1} 14:15"))
    out = take_outbox(session)
    assert f"Finish {order.code}" in body(out, musa.phone) and "still delivering" in body(out, ADMIN)
    assert "still delivering" in body(say(session, ADMIN, "/bikes", kla(f"{DAY1} 14:20")), ADMIN)
    assert "NOT HANDED BACK" not in body(say(session, ADMIN, "/bikes", kla(f"{DAY1} 14:20")), ADMIN)
    advance(session, order, musa, S.DELIVERED, at=kla(f"{DAY1} 14:40"))
    shifts.watch(session, kla(f"{DAY1} 15:40"))
    out = take_outbox(session)
    assert "Musa K hasn't handed back EV-01 (UFA123B) yet (due back 15:40)" in body(out, ADMIN)
    assert body(out, okello.phone) == ""


def test_a_waiting_rider_goes_off_shift_without_handing_back_a_bike_they_never_had(session):
    bike, musa, okello, order = _day_rider_still_out(session)
    tap(session, okello.phone, "r:here", kla(f"{DAY1} 14:00"))
    out = tap(session, okello.phone, "r:off", kla(f"{DAY1} 17:00"))
    assert "Send photos of the bike" not in body(out) and "You're off shift" in body(out)
    assert session.execute(select(BikeCheck).where(BikeCheck.kind == "return")).first() is None
    assert shifts.holder(session, bike.id).rider_id == musa.id


def test_jobs_taken_after_the_shift_dont_extend_the_bike_deadline(session):
    bike, musa, okello, order = _day_rider_still_out(session)
    advance(session, order, musa, S.DELIVERED, at=kla(f"{DAY1} 14:30"))  # under way at 14:00: counts
    shift = session.execute(select(Shift).where(Shift.rider_id == musa.id)).scalar_one()
    assert shifts.return_deadline(session, shift) == kla(f"{DAY1} 15:30")
    later = advance(session, book(session, make_merchant(session)), musa, S.ASSIGNED, at=kla(f"{DAY1} 15:00"))
    advance(session, later, musa, S.DELIVERED, at=kla(f"{DAY1} 16:00"))  # taken after: doesn't count
    assert shifts.return_deadline(session, shift) == kla(f"{DAY1} 15:30")


def test_a_bike_closed_at_nine_without_a_return_doesn_t_remove_the_next_deadline(session):
    bike = make_bike(session)
    evening = rostered(session, bike, "B", name="Okello P")
    morning = rostered(session, bike, "A")
    tap(session, evening.phone, "r:here", kla(f"{DAY1} 14:00"))
    say(session, evening.phone, "done", kla(f"{DAY1} 20:50"))
    shifts.watch(session, kla(f"{DAY1} 21:01"))  # closed at 20:50, never recorded as handed back
    take_outbox(session)
    shifts.watch(session, kla("2026-12-02 08:30"))
    assert "No-show: Musa K" in body(take_outbox(session), ADMIN)
    assert morning.on_shift is False
