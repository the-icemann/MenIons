"""Jobs that change hands: riders giving one back, the office moving one at any stage, at most
three at once, and the alerts for jobs that aren't moving."""

import pytest
from sqlalchemy import select

from app import jobs, orders, shifts
from app.config import get_settings
from app.messaging import take_outbox
from app.models import AdminAlert, OrderEvent, OrderStatus
from app.orders import TransitionConditionFailed
from tests.conftest import advance, book, make_merchant, make_rider
from tests.test_arrival import at, start, two  # noqa: F401
from tests.test_shifts import (  # noqa: F401
    ADMIN,
    body,
    buttons,
    fake_provider,
    photo,
    say,
    tap,
)

S = OrderStatus


@pytest.fixture
def shop(session):
    return make_merchant(session, at=at("00:01"), pickup_text="Shop 12, Kisementi", pickup_lat=0.3476, pickup_lng=32.5825)


@pytest.fixture
def riders(session, monkeypatch):
    monkeypatch.setattr("app.bots.effects.utcnow", lambda: at("09:00"))
    return make_rider(session), make_rider(session, name="Okello P"), make_rider(session, name="Nakato S")


def job(session, shop, rider=None, to=S.READY, clock="09:00"):
    order = advance(session, book(session, shop, at=at(clock)), rider, to, at=at(clock))
    take_outbox(session)
    return order


def phones(out, button):
    return {m.phone for m in out if any(b == button for b, _ in m.buttons)}


def watch(session, clock):
    take_outbox(session)
    jobs.watch(session, at(clock))
    return take_outbox(session)


# --- Giving a job back ------------------------------------------------------------------------------


def test_a_rider_gives_a_job_back_and_the_others_are_offered_it(session, shop, riders):
    musa, okello, nakato = riders
    order = job(session, shop, musa, S.ASSIGNED)
    out = tap(session, musa.phone, f"gb:{order.id}", at("09:05"))
    rows = [r["id"] for m in out for sec in m.sections for r in sec["rows"]]
    assert f"gr:{order.id}:bike" in rows and order.status == S.ASSIGNED  # asks why first
    out = tap(session, musa.phone, f"gr:{order.id}:shop_not_ready", at("09:06"))
    assert order.status == S.READY and order.rider_id is None
    assert phones(out, f"acc:{order.id}") == {okello.phone, nakato.phone}  # not Musa again
    assert "gave back" in body(out, ADMIN) and "shop closed or not ready" in body(out, ADMIN)
    assert "finding another rider" in body(out, shop.phone) and "shared their location" not in body(out, shop.phone)
    tap(session, okello.phone, f"acc:{order.id}", at("09:07"))
    assert order.rider_id == okello.id


def test_a_job_cant_be_given_back_once_collected_or_by_someone_else(session, shop, riders):
    musa, okello, _ = riders
    order = job(session, shop, musa, S.PICKED_UP)
    assert "already have the parcel" in body(tap(session, musa.phone, f"gr:{order.id}:bike", at("09:05")))
    other = job(session, shop, musa, S.ASSIGNED)
    tap(session, okello.phone, f"gr:{other.id}:bike", at("09:05"))
    assert order.status == S.PICKED_UP and other.status == S.ASSIGNED and other.rider_id == musa.id


def test_the_next_job_is_not_one_the_rider_gave_back(session, shop, riders):
    musa, *_ = riders
    back = job(session, shop, musa, S.ASSIGNED)
    tap(session, musa.phone, f"gr:{back.id}:too_far", at("09:05"))
    done = job(session, shop, musa, S.PICKED_UP)
    photo_at = at("09:20")
    tap(session, musa.phone, f"dl:{done.id}", photo_at)
    photo(session, musa.phone, photo_at)
    out = say(session, musa.phone, done.drop_code, photo_at)
    assert done.status == S.DELIVERED and "No jobs waiting" in body(out, musa.phone)


# --- The office moves a job ----------------------------------------------------------------------------


def test_moving_a_job_not_collected_yet(session, shop, riders):
    musa, okello, _ = riders
    order = job(session, shop, musa, S.ASSIGNED)
    out = say(session, ADMIN, f"/assign {order.code} {okello.phone}", at("09:10"))
    assert order.rider_id == okello.id and order.status == S.ASSIGNED and order.collect_from is None
    assert "You don't need to collect it" in body(out, musa.phone)
    assert f"Pick up: {shop.shop_name}" in body(out, okello.phone)
    assert "is coming to pick up" in body(out, shop.phone)
    assert "already has this job" in body(say(session, ADMIN, f"/assign {order.code} {okello.phone}", at("09:11")))


def test_moving_a_parcel_from_the_rider_who_has_it(session, shop, riders):
    musa, okello, _ = riders
    order = job(session, shop, musa, S.PICKED_UP)
    out = say(session, ADMIN, f"/assign {order.code} {okello.phone}", at("09:30"))
    assert order.status == S.ASSIGNED and order.collect_from == f"rider:{musa.id}"
    assert "hand it to Okello P" in body(out, musa.phone)
    assert "Pick up: our rider Musa K" in body(out, okello.phone)
    assert "to collect from our rider Musa K" in body(out, ADMIN) and "is now delivering" in body(out, shop.phone)
    # The shop can't cancel a parcel that has left it.
    with pytest.raises(TransitionConditionFailed, match="left the shop"):
        orders.transition(session, order, S.CANCELLED, "merchant", shop.id)
    # Okello photographs the parcel on taking it over, then delivers as usual.
    tap(session, okello.phone, f"pu:{order.id}", at("09:50"))
    photo(session, okello.phone, at("09:50"))
    assert order.status == S.ASSIGNED  # Musa's photos don't count: Okello sends two of their own
    photo(session, okello.phone, at("09:50"))
    out = tap(session, okello.phone, "r:parcel_done", at("09:51"))
    assert order.status == S.PICKED_UP and order.collect_from is None
    assert order.drop_code in body(out, order.customer_phone) and "Okello P" in body(out, order.customer_phone)
    moved = session.execute(
        select(OrderEvent).where(OrderEvent.order_id == order.id, OrderEvent.from_status == "PICKED_UP")
    ).scalar_one()
    assert moved.data["from_rider_id"] == musa.id and moved.actor == "admin"


def test_a_parcel_brought_to_the_office(session, shop, riders):
    musa, okello, _ = riders
    order = job(session, shop, musa, S.PICKED_UP)
    say(session, ADMIN, f"/assign {order.code} {okello.phone}", at("09:30"))
    out = say(session, ADMIN, f"/assign {order.code} {okello.phone} office", at("09:40"))  # it's here after all
    assert order.collect_from == "office" and "Pick up: the Menions office" in body(out, okello.phone)
    fresh = job(session, shop, musa, S.ASSIGNED)
    assert "hasn't left the shop" in body(say(session, ADMIN, f"/assign {fresh.code} {okello.phone} office", at("09:41")))


def test_a_failed_delivery_is_collected_at_the_office(session, shop, riders):
    musa, okello, _ = riders
    order = job(session, shop, musa, S.FAILED)
    out = say(session, ADMIN, f"/reschedule {order.code}", at("10:00"))
    assert order.status == S.READY and "Pick up: the Menions office" in body(out, okello.phone)
    other = job(session, shop, musa, S.FAILED)
    say(session, ADMIN, f"/assign {other.code} {okello.phone}", at("10:05"))
    assert other.rider_id == okello.id and other.collect_from == "office"


def test_the_office_can_cancel_after_collection_and_the_drop_stays_used(session, shop, riders):
    musa, *_ = riders
    for state in (S.PICKED_UP, S.FAILED):
        order = job(session, shop, musa, state)
        left = shop.drops_left
        out = say(session, ADMIN, f"/cancel {order.code}", at("10:00"))
        assert order.status == S.CANCELLED and shop.drops_left == left
        assert "must go back to the shop" in body(out, ADMIN)


def test_removing_a_rider_releases_their_jobs(session, shop, riders):
    musa, okello, _ = riders
    waiting, carrying = job(session, shop, musa, S.ASSIGNED), job(session, shop, musa, S.PICKED_UP)
    out = say(session, ADMIN, f"/rider remove {musa.phone}", at("10:00"))
    assert waiting.status == S.READY and carrying.rider_id == musa.id
    assert f"Back in the queue: {waiting.code}" in body(out, ADMIN)
    assert f"still have the parcel(s) for {carrying.code}" in body(out, ADMIN)
    say(session, ADMIN, f"/assign {carrying.code} {okello.phone}", at("10:05"))
    assert carrying.rider_id == okello.id


def test_the_bike_deadline_counts_from_when_the_job_was_moved(session, shop, two):  # noqa: F811
    _, musa, _ = two
    shift = start(session, musa)
    order = job(session, shop, musa, S.PICKED_UP, "13:20")
    other = make_rider(session, name="Nakato S")
    say(session, ADMIN, f"/assign {order.code} {other.phone}", at("15:00"))
    assert shifts.return_deadline(session, shift) == at("16:00")


# --- Three at once ----------------------------------------------------------------------------------------


def test_a_rider_holds_at_most_three_jobs(session, shop, riders):
    musa, okello, _ = riders
    held = [job(session, shop, musa, S.ASSIGNED) for _ in range(3)]
    fourth = job(session, shop)
    out = tap(session, musa.phone, f"acc:{fourth.id}", at("09:10"))
    assert fourth.status == S.READY and "You have 3 jobs, the most you can hold" in body(out)
    with pytest.raises(TransitionConditionFailed, match="too_many_jobs"):
        orders.transition(session, fourth, S.ASSIGNED, "rider", musa.id)
    assert not shifts.can_get_offers(session, musa, at("09:10")) and shifts.can_get_offers(session, okello, at("09:10"))
    out = say(session, ADMIN, f"/assign {fourth.code} {musa.phone}", at("09:11"))  # the office may
    assert fourth.rider_id == musa.id and "now has 4 jobs" in body(out, ADMIN)
    for order in held[:2]:
        tap(session, musa.phone, f"gr:{order.id}:other", at("09:12"))
    assert shifts.can_get_offers(session, musa, at("09:13"))


def test_jobs_waiting_are_shown_once_the_bike_is_checked(session, shop, two):  # noqa: F811
    _, musa, _ = two
    order = job(session, shop, clock="06:30")
    tap(session, musa.phone, "r:here", at("06:50"))
    out = tap(session, musa.phone, "r:bike_ok", at("06:52"))
    assert f"acc:{order.id}" in [r["id"] for m in out for sec in m.sections for r in sec["rows"]]


# --- Jobs that aren't moving -----------------------------------------------------------------------------------


def test_a_job_nobody_takes_is_offered_again_and_the_office_told(session, shop, riders):
    order = job(session, shop)
    assert watch(session, "09:14") == []
    out = watch(session, "09:15")
    assert f"{order.code} ({shop.shop_name} → {order.customer_name}) has waited 15 min" in body(out, ADMIN)
    assert phones(out, f"acc:{order.id}") == {r.phone for r in riders}
    assert watch(session, "09:16") == [] and watch(session, "10:14") == []
    assert "has waited 75 min" in body(watch(session, "10:15"), ADMIN)
    assert len(session.execute(select(AdminAlert).where(AdminAlert.kind == "job_stuck")).scalars().all()) == 2


def test_a_job_waiting_overnight_counts_from_the_morning(session, shop, riders):
    job(session, shop, clock="04:00")
    assert watch(session, "05:00") == [] and watch(session, "07:14") == []
    assert "for a rider" in body(watch(session, "07:15"), ADMIN)


def test_a_rider_who_takes_too_long_is_asked_and_the_office_told(session, shop, riders):
    musa, okello, _ = riders
    order = job(session, shop, musa, S.ASSIGNED)
    assert watch(session, "09:44") == []
    out = watch(session, "09:45")
    assert "Have you collected the parcel?" in body(out, musa.phone)
    assert [b for b, _ in buttons(out, musa.phone)] == [f"pu:{order.id}", f"gb:{order.id}"]
    assert "Musa K hasn't collected" in body(out, ADMIN) and f"/assign {order.code}" in body(out, ADMIN)
    # Given to Okello: the clock starts again.
    say(session, ADMIN, f"/assign {order.code} {okello.phone}", at("09:50"))
    assert watch(session, "10:34") == []
    assert "Okello P hasn't collected" in body(watch(session, "10:35"), ADMIN)


def test_a_parcel_not_delivered(session, shop, riders, monkeypatch):
    musa, *_ = riders
    order = job(session, shop, musa, S.PICKED_UP)
    assert watch(session, "10:29") == []
    out = watch(session, "10:30")
    assert "hasn't delivered" in body(out, ADMIN) and f"dl:{order.id}" in dict(buttons(out, musa.phone))
    late = job(session, shop, musa, S.PICKED_UP, "20:50")
    out = watch(session, "22:20")  # after hours too, once
    assert late.code in body(out, ADMIN)
    assert watch(session, "23:30") == []
    monkeypatch.setattr(get_settings(), "job_delivery_minutes", 0)
    assert watch(session, "12:00") == []
