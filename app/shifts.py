"""Rider shifts: the roster, starting and ending shifts, GPS check-ins and bike handovers.

The working day (07:00-21:00 Kampala by default) splits at 14:00 into a day and an evening
shift. A rostered rider has a bike and a rotation group: group A rides the day shift in the
first fortnight from ROTATION_START and the evening shift in the next, group B the opposite.
Riders without a group work "extra" shifts whenever they choose.

Only a button starts a shift, never a plain message: "I'm at the office" for a rostered rider, from
SHIFT_EARLY_MINUTES before the shift until the collection deadline (SHIFT_COLLECT_MINUTES after the
start: 08:30 and 15:30; later only with /startshift), "Go on shift" for a rider on their own
motorbike. Every start asks for a GPS check-in through a one-time link (app/checkin.py), which must
be near the office for a company bike; more links follow during the shift.

Jobs go only to a rider on shift with something to ride: a company bike they have checked over and
that isn't out for repair, or their own if own bikes are allowed (OWN_BIKES_ALLOWED, off for now)
and the office allows it for this rider (Rider.own_bike): works_own_bike.

Everything that happens is written to rider_events, the append-only activity trail.
Nothing here commits or sends: messages are queued on the session's outbox.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.orm import Session

from app import eta
from app.bots.common import local_phone
from app.clock import KAMPALA, kampala_date
from app.config import get_settings
from app.messaging import outbox
from app.models import (
    Bike,
    BikeCheck,
    BikePhoto,
    CheckIn,
    EventKind,
    Order,
    OrderEvent,
    OrderStatus,
    Rider,
    RiderEvent,
    Shift,
)
from app.whatsapp import templates

DAY, EVENING, EXTRA = "day", "evening", "extra"
IN_PROGRESS = (OrderStatus.ASSIGNED, OrderStatus.PICKED_UP)
CHECKIN_VALID = timedelta(hours=3)
CHECKIN_REMINDER_AFTER = timedelta(minutes=5)
# A location link sent during the shift and not opened for this long: the office is told.
LOCATION_MISSED_AFTER = timedelta(minutes=30)
RETURN_NUDGE_AFTER = timedelta(minutes=15)
# After the return deadline: the office is told to call (+15 min), then gets "possibly missing" (+45).
RETURN_CALL_AFTER = timedelta(minutes=15)
MISSING_AFTER = timedelta(minutes=45)
# A rider still delivering at the end of their shift brings the bike back within this of the
# customer confirming the delivery (or it failing).
RETURN_LEEWAY = timedelta(hours=1)
# A delivery in progress pauses the bike alerts, but only this long past the return time.
JOB_PAUSE_LIMIT = timedelta(hours=2)
# "Not working" can undo a shift start only this soon after it, and before taking the bike.
NOT_WORKING_WINDOW = timedelta(minutes=15)
LAST_CALL = timedelta(minutes=30)
MIN_RETURN_PHOTOS = 2


# --- The activity trail ---------------------------------------------------------------------


def log(
    session: Session,
    kind: str,
    at: datetime,
    *,
    rider: Rider | None = None,
    bike_id: int | None = None,
    shift: Shift | None = None,
    order_id: int | None = None,
    actor: str = "system",
    actor_id: str | None = None,
    **data,
) -> None:
    """Append one row to rider_events. `data` takes ids and small facts, never personal details."""
    session.add(
        RiderEvent(
            at=at,
            kind=kind,
            rider_id=rider.id if rider else None,
            bike_id=bike_id if bike_id is not None else (shift.bike_id if shift else None),
            shift_id=shift.id if shift else None,
            order_id=order_id,
            actor=actor,
            actor_id=actor_id,
            data=data,
        )
    )
    session.flush()


def logged(session: Session, kind: str, rider: Rider, key: str) -> bool:
    return bool(
        session.execute(
            select(
                exists().where(
                    RiderEvent.kind == kind, RiderEvent.rider_id == rider.id, RiderEvent.data["key"].astext == key
                )
            )
        ).scalar()
    )


# --- Time and the roster ----------------------------------------------------------------------


def at_hour(day: date, hour: int) -> datetime:
    """The UTC moment of `hour`:00 Kampala time on `day` (24 means the next midnight)."""
    local = datetime.combine(day, time.min, tzinfo=KAMPALA) + timedelta(hours=hour)
    return local.astimezone(UTC)


def is_working_hours(at: datetime) -> bool:
    settings = get_settings()
    day = kampala_date(at)
    return at_hour(day, settings.shift_day_start_hour) <= at < at_hour(day, settings.shift_day_end_hour)


def rotation_kind(group: str, day: date) -> str:
    """Which shift a rotation group rides on `day`."""
    fortnight = (day - get_settings().rotation_start).days // 14
    first_half = fortnight % 2 == 0
    return DAY if first_half == (group == "A") else EVENING


@dataclass(frozen=True)
class Slot:
    kind: str
    day: date
    start: datetime
    end: datetime
    bike_id: int | None

    @property
    def key(self) -> str:
        return f"{self.day.isoformat()}:{self.kind}"


def slot_for(rider: Rider, day: date) -> Slot | None:
    """The rostered shift for this rider on `day`, or None if they aren't rostered."""
    if rider.rotation_group is None:
        return None
    settings = get_settings()
    kind = rotation_kind(rider.rotation_group, day)
    hours = (
        (settings.shift_day_start_hour, settings.shift_change_hour)
        if kind == DAY
        else (settings.shift_change_hour, settings.shift_day_end_hour)
    )
    return Slot(kind, day, at_hour(day, hours[0]), at_hour(day, hours[1]), rider.bike_id)


def opens_at(slot: Slot) -> datetime:
    """The rostered shift can be started from this early."""
    return slot.start - timedelta(minutes=get_settings().shift_early_minutes)


# Stands for "no deadline yet": the bike is still out with the previous rider.
NO_DEADLINE = datetime.max.replace(tzinfo=UTC)


def bike_out_at_start(session: Session, slot: Slot, rider: Rider) -> tuple[bool, datetime | None]:
    """Was the slot's bike still with another rider when the slot began? (out, handed back at):
    (False, None) it was at the office; (True, None) it still is out; (True, t) back at t."""
    if not slot.bike_id:
        return False, None
    previous = session.execute(
        select(Shift)
        .where(Shift.bike_id == slot.bike_id, Shift.rider_id != rider.id, Shift.started_at < slot.start,
               or_(Shift.end_reason.is_(None), Shift.end_reason != "not_working"))
        .order_by(Shift.started_at.desc())
    ).scalars().first()  # fmt: skip
    if previous is None:
        return False, None
    back = session.execute(
        select(func.min(BikeCheck.at)).where(BikeCheck.shift_id == previous.id, BikeCheck.kind == "return")
    ).scalar()
    if back is not None and back <= slot.start:
        return False, None
    if back is None and previous.ended_at is not None and previous.ended_at < slot.start:
        # Closed before this slot (say at 21:00) and never recorded as handed back: most likely
        # at the office and nobody sent /bike back. The bike alerts deal with it if it isn't;
        # the usual deadline applies.
        return False, None
    return True, back


def collect_by(session: Session, slot: Slot, rider: Rider) -> datetime:
    """The latest a rider may collect the bike and start their rostered shift: 08:30 / 15:30, or,
    if the previous rider still had the bike when the slot began, SHIFT_COLLECT_MINUTES after it
    was handed back (no deadline at all while it's still out)."""
    window = timedelta(minutes=get_settings().shift_collect_minutes)
    out, back = bike_out_at_start(session, slot, rider)
    if not out:
        return slot.start + window
    return NO_DEADLINE if back is None else max(slot.start, back) + window


def _started_slot(session: Session, rider: Rider, slot: Slot) -> bool:
    """Any shift in this slot, even one the rider cancelled (no reminders or no-show alert then)."""
    q = select(Shift.id).where(Shift.rider_id == rider.id, Shift.day == slot.day, Shift.kind == slot.kind)
    return session.execute(q.limit(1)).scalar() is not None


# A shift ended like this means the rider no longer has the bike (or never took it).
GAVE_UP_BIKE = ("not_working", "handover", "admin")


def _collected(session: Session, rider: Rider, slot: Slot) -> bool:
    """The rider took the bike in this slot and still has it: a shift of the slot that is open,
    or was closed by the system (idle, end of day) rather than given up."""
    q = select(Shift.id).where(
        Shift.rider_id == rider.id,
        Shift.day == slot.day,
        Shift.kind == slot.kind,
        (Shift.end_reason.is_(None)) | (Shift.end_reason.not_in(GAVE_UP_BIKE)),
    )
    return session.execute(q.limit(1)).scalar() is not None


def already_worked(session: Session, rider: Rider, slot: Slot) -> bool:
    """The rider has done their shift for this day: they finished this slot's, or worked the other
    one (covering for someone, or their group changed). They aren't asked to come again, and only
    the office can start another shift for them. Extra shifts on their own motorbike and starts
    they cancelled don't count."""
    q = select(Shift.id).where(
        Shift.rider_id == rider.id,
        Shift.day == slot.day,
        Shift.kind != EXTRA,
        or_(Shift.end_reason.is_(None), Shift.end_reason != "not_working"),
        or_(Shift.kind != slot.kind, Shift.end_reason.in_(("button", "handover", "admin"))),
    )
    return session.execute(q.limit(1)).scalar() is not None


def startable_slot(session: Session, rider: Rider, at: datetime, *, force: bool = False) -> Slot | None:
    """The rostered slot a shift started now belongs to, or None (an extra shift, no bike).

    From SHIFT_EARLY_MINUTES before the slot until the collection deadline. After the deadline
    only if the rider collected the bike in this slot and still has it (a shift the system
    closed, coming back), or an admin forces it (/startshift). Cancelling with "Not working",
    handing the bike back or the office ending the shift all count as giving the bike up."""
    slot = slot_for(rider, kampala_date(at))
    if slot is None or not opens_at(slot) <= at < slot.end:
        return None
    if force:
        return slot
    if already_worked(session, rider, slot):
        return None
    if at < collect_by(session, slot, rider) or _collected(session, rider, slot):
        return slot
    return None


def missed_collection(session: Session, rider: Rider, at: datetime) -> Slot | None:
    """The slot whose bike the rider didn't collect in time, while it is still running."""
    slot = slot_for(rider, kampala_date(at))
    if slot is None or not collect_by(session, slot, rider) <= at < slot.end or _collected(session, rider, slot):
        return None
    if already_worked(session, rider, slot):
        return None
    return slot


def bike_label(session: Session, bike_id: int | None) -> str:
    bike = session.get(Bike, bike_id) if bike_id else None
    if bike is None:
        return ""
    return f"{bike.code} ({bike.plate})" if bike.plate else bike.code


def local_time(at: datetime) -> str:
    return at.astimezone(KAMPALA).strftime("%H:%M")


# --- Shifts -------------------------------------------------------------------------------------


def open_shift(session: Session, rider: Rider) -> Shift | None:
    return session.execute(
        select(Shift).where(Shift.rider_id == rider.id, Shift.ended_at.is_(None))
    ).scalar_one_or_none()


def jobs_in_progress(session: Session, rider: Rider) -> int:
    return session.execute(
        select(func.count(Order.id)).where(Order.rider_id == rider.id, Order.status.in_(IN_PROGRESS))
    ).scalar_one()


def said_cant_come(session: Session, rider: Rider, slot: Slot) -> bool:
    return logged(session, "cant_come", rider, slot.key)


def running_slot(bike: Bike, at: datetime) -> Slot | None:
    """The shift of the working day that covers `at`, on this bike: what a rider covering for
    someone works. None outside the working day."""
    settings, day = get_settings(), kampala_date(at)
    start, change, end = (
        at_hour(day, hour)
        for hour in (settings.shift_day_start_hour, settings.shift_change_hour, settings.shift_day_end_hour)
    )
    if not start - timedelta(minutes=settings.shift_early_minutes) <= at < end:
        return None
    return Slot(DAY, day, start, change, bike.id) if at < change else Slot(EVENING, day, change, end, bike.id)


@dataclass
class Started:
    shift: Shift
    check_in: CheckIn | None
    slot: Slot | None


def start_shift(
    session: Session, rider: Rider, at: datetime, source: str, *, check_in: bool = True, force_slot: bool = False,
    cover: Slot | None = None,
) -> Started:
    """Open a shift (or return the one already open). In the rider's rostered slot it is that
    slot's shift, with their bike; with `cover`, that slot and bike in someone else's place;
    otherwise an extra shift without a company bike."""
    existing = open_shift(session, rider)
    if existing is not None:
        rider.on_shift = True
        return Started(existing, None, None)
    slot = cover or startable_slot(session, rider, at, force=force_slot)
    late = None
    if slot is not None and cover is None:
        # Lateness counts from when the bike was there: the slot's start, or when the previous
        # rider handed it back (not late at all if it still isn't back).
        out, back = bike_out_at_start(session, slot, rider)
        since = slot.start if not out else (at if back is None else max(slot.start, back))
        late = max(0, int((at - since).total_seconds() // 60))
    shift = Shift(
        rider_id=rider.id,
        bike_id=slot.bike_id if slot else None,
        kind=slot.kind if slot else EXTRA,
        day=slot.day if slot else kampala_date(at),
        scheduled_start=slot.start if slot else None,
        scheduled_end=slot.end if slot else None,
        started_at=at,
        start_source=source,
        late_minutes=late,
        last_activity_at=at,
    )
    session.add(shift)
    rider.on_shift = True
    session.flush()
    log(session, "shift_started", at, rider=rider, shift=shift, actor="rider" if source != "admin" else "admin",
        source=source, shift_kind=shift.kind, late_minutes=late)  # fmt: skip
    ci = create_check_in(session, rider, shift, at) if check_in else None
    return Started(shift, ci, slot)


def convert_to_slot(session: Session, rider: Rider, at: datetime, *, force: bool = False) -> Started | None:
    """A rostered rider on an extra shift (their own motorbike) who arrives for their slot: the
    extra shift ends and the rostered one, with the company bike, starts."""
    shift = open_shift(session, rider)
    if shift is None or shift.kind != EXTRA or rider.rotation_group is None:
        return None
    slot = startable_slot(session, rider, at, force=force)
    if slot is None or _started_slot(session, rider, slot):
        return None
    end_shift(session, rider, shift, at, "button", actor="system")
    return start_shift(session, rider, at, "admin" if force else "button", force_slot=force)


def ensure_check_in(session: Session, rider: Rider, at: datetime) -> CheckIn | None:
    """A fresh link for a rider on shift whose last one expired unused (the page tells them to
    send a message for a new one) or, in strict mode, who hasn't checked in and has no link still
    valid (say the shift predates check-ins). None if nothing is needed."""
    shift = open_shift(session, rider)
    if shift is None:
        return None
    last = _last_check_in(session, shift)
    if last is not None and last.done_at is None:
        return create_check_in(session, rider, shift, at, last.purpose) if last.expires_at <= at else None
    if get_settings().checkin_mode != "strict" or checked_in(session, rider, shift, at):
        return None
    return create_check_in(session, rider, shift, at)


def _last_check_in(session: Session, shift: Shift) -> CheckIn | None:
    return (
        session.execute(select(CheckIn).where(CheckIn.shift_id == shift.id).order_by(CheckIn.id.desc()))
        .scalars()
        .first()
    )


def touch(session: Session, rider: Rider, at: datetime) -> Shift | None:
    """Record activity on the open shift. A rider marked on shift without a shift row (from
    before shifts were recorded) gets one, silently and without a check-in."""
    shift = open_shift(session, rider)
    if shift is None and rider.on_shift:
        shift = start_shift(session, rider, at, "button", check_in=False).shift
    if shift is not None and at > shift.last_activity_at:
        shift.last_activity_at = at
    return shift


def end_shift(
    session: Session,
    rider: Rider,
    shift: Shift | None,
    at: datetime,
    reason: str,
    *,
    ended_at: datetime | None = None,
    actor: str = "rider",
    actor_id: str | None = None,
) -> None:
    rider.on_shift = False
    if shift is None or shift.ended_at is not None:
        return
    shift.ended_at = max(ended_at or at, shift.started_at)
    shift.end_reason = reason
    session.flush()
    worked = int((shift.ended_at - shift.started_at).total_seconds() // 60)
    log(session, "shift_ended", at, rider=rider, shift=shift, actor=actor, actor_id=actor_id, reason=reason,
        minutes=worked)  # fmt: skip
    # A bike not handed back stays with the rider (holder()); _watch_bikes escalates from here.


# --- GPS check-ins -----------------------------------------------------------------------------


def create_check_in(
    session: Session, rider: Rider, shift: Shift | None, at: datetime, purpose: str = "shift_start"
) -> CheckIn:
    ci = CheckIn(
        rider_id=rider.id,
        shift_id=shift.id if shift else None,
        purpose=purpose,
        token=secrets.token_urlsafe(24),
        requested_at=at,
        expires_at=at + CHECKIN_VALID,
    )
    session.add(ci)
    session.flush()
    return ci


def check_in_link(ci: CheckIn) -> str:
    return f"{get_settings().public_base_url.rstrip('/')}/c/{ci.token}"


def check_in_prompt(ci: CheckIn) -> str:
    if ci.purpose == "during_shift":
        return (
            "📍 Where are you now? When you've stopped somewhere safe, open this link and tap *Allow*.\n"
            + check_in_link(ci)
        )
    strict = get_settings().checkin_mode == "strict"
    why = "Job offers start once you've checked in." if strict else "It takes 3 seconds."
    return (
        "📍 Check in: open this link and tap *Allow* when your phone asks for your location. "
        f"{why}\n{check_in_link(ci)}"
    )


class CheckInRefused(Exception):
    pass


def record_check_in(
    session: Session, ci: CheckIn, lat: float, lng: float, accuracy_m: float | None, at: datetime
) -> Rider:
    if ci.done_at is not None:
        raise CheckInRefused("already_done")
    if at >= ci.expires_at:
        raise CheckInRefused("expired")
    if not (-90 <= lat <= 90 and -180 <= lng <= 180) or (accuracy_m is not None and accuracy_m < 0):
        raise CheckInRefused("bad_position")
    ci.lat, ci.lng, ci.accuracy_m, ci.done_at = lat, lng, accuracy_m, at
    rider = session.get(Rider, ci.rider_id)
    shift = session.get(Shift, ci.shift_id) if ci.shift_id else None
    ci.at_office = _at_office(session, ci, shift)
    log(session, "check_in", at, rider=rider, shift=shift, actor="rider", check_in_id=ci.id, purpose=ci.purpose,
        at_office=ci.at_office,
        accuracy_m=round(accuracy_m) if accuracy_m is not None else None)  # fmt: skip
    if shift is not None and shift.ended_at is None and at > shift.last_activity_at:
        shift.last_activity_at = at
    return rider


def office_distance_m(lat: float, lng: float) -> int | None:
    pin = get_settings().office_pin
    return None if pin is None else round(eta.distance_km(lat, lng, *pin) * 1000)


def _at_office(session: Session, ci: CheckIn, shift: Shift | None) -> bool | None:
    """Was the check-in that starts a shift on a company bike made at the office? None when it
    isn't compared: no office pin, their own motorbike, or a rider coming back to a shift that was
    closed, who already has the bike."""
    if ci.purpose != "shift_start" or shift is None or not shift.bike_id:
        return None
    had_bike = session.execute(
        select(BikeCheck.id).join(Shift, Shift.id == BikeCheck.shift_id).where(
            BikeCheck.kind == "receive", Shift.id != shift.id,
            Shift.rider_id == shift.rider_id, Shift.bike_id == shift.bike_id, Shift.day == shift.day,
            Shift.kind == shift.kind,
        ).limit(1)
    ).scalar()  # fmt: skip
    away = office_distance_m(ci.lat, ci.lng)
    if away is None or had_bike is not None:
        return None
    # Phones are often off by tens of metres indoors: give the stated error, up to 200 m.
    return away <= get_settings().office_radius_m + min(ci.accuracy_m or 0, 200)


def _check_ins_at_start(session: Session, shift: Shift) -> list[CheckIn]:
    return list(
        session.execute(
            select(CheckIn).where(
                CheckIn.shift_id == shift.id, CheckIn.purpose == "shift_start", CheckIn.done_at.is_not(None)
            )
        ).scalars()
    )


def checked_in(session: Session, rider: Rider, shift: Shift | None, at: datetime) -> bool:
    if rider.checkin_waived_on == kampala_date(at):
        return True
    return shift is not None and any(ci.at_office is not False for ci in _check_ins_at_start(session, shift))


def away_from_office(session: Session, rider: Rider, shift: Shift | None, at: datetime) -> bool:
    """They checked in to start on a company bike, but only from somewhere else."""
    if shift is None or checked_in(session, rider, shift, at):
        return False
    return bool(_check_ins_at_start(session, shift))


def near_shift_end(shift: Shift | None, at: datetime) -> bool:
    """In the last SHIFT_LAST_OFFER_MINUTES of a rostered shift (or past its end)."""
    if shift is None or shift.scheduled_end is None:
        return False
    return at >= shift.scheduled_end - timedelta(minutes=get_settings().shift_last_offer_minutes)


def waiting_for_bike(session: Session, shift: Shift | None) -> bool:
    """A rostered shift on hold: its bike is still with the previous rider, or it came back and
    this rider hasn't checked it over yet (after having had to wait for it)."""
    if shift is None or not shift.bike_id or received(session, shift):
        return False
    if held_by_other(session, shift) is not None:
        return True
    rider = session.get(Rider, shift.rider_id)
    return logged(session, "bike_wait", rider, str(shift.id))


def works_own_bike(rider: Rider) -> bool:
    """May this rider work on their own motorbike? Only while own bikes are allowed at all."""
    return get_settings().own_bikes_allowed and rider.own_bike


def can_ride(session: Session, rider: Rider, shift: Shift | None) -> bool:
    """Do they have something safe to ride: the shift's bike, checked over and not out for
    repair, or their own motorbike if that's allowed?"""
    if shift is not None and shift.bike_id:
        return received(session, shift) and session.get(Bike, shift.bike_id).repair_since is None
    return works_own_bike(rider)


def hands_full(session: Session, rider: Rider) -> bool:
    return jobs_in_progress(session, rider) >= get_settings().max_jobs_per_rider


def can_get_offers(session: Session, rider: Rider, at: datetime) -> bool:
    """Whether a rider on shift is offered new jobs now."""
    shift = open_shift(session, rider)
    if get_settings().checkin_mode == "strict" and not checked_in(session, rider, shift, at):
        return False
    if away_from_office(session, rider, shift, at) or not can_ride(session, rider, shift):
        return False
    return not near_shift_end(shift, at) and not hands_full(session, rider)


def riders_waiting_for(session: Session, bike_id: int, *, besides: int | None = None) -> list[Shift]:
    """Open shifts on hold for this bike: started while someone else had it, not yet checked over."""
    shifts_ = session.execute(
        select(Shift).where(Shift.bike_id == bike_id, Shift.ended_at.is_(None)).order_by(Shift.started_at)
    ).scalars()
    return [s for s in shifts_ if s.rider_id != besides and waiting_for_bike(session, s)]


# --- Bikes ------------------------------------------------------------------------------------


def last_return(session: Session, bike_id: int) -> BikeCheck | None:
    return (
        session.execute(
            select(BikeCheck)
            .where(BikeCheck.bike_id == bike_id, BikeCheck.kind == "return")
            .order_by(BikeCheck.id.desc())
        )
        .scalars()
        .first()
    )


def returned_since(session: Session, shift: Shift) -> bool:
    return (
        session.execute(
            select(BikeCheck.id).where(BikeCheck.shift_id == shift.id, BikeCheck.kind == "return").limit(1)
        ).scalar()
        is not None
    )


def unreturned_shift(session: Session, rider: Rider, at: datetime) -> Shift | None:
    """The rider's open bike shift, or their last one (ended in the past 12 hours) whose bike
    was never handed back on WhatsApp: a shift closed at 21:00 can still be handed over."""
    shift = open_shift(session, rider)
    if shift is None:
        shift = session.execute(
            select(Shift)
            .where(Shift.rider_id == rider.id, Shift.bike_id.is_not(None), Shift.end_reason != "not_working",
                   Shift.ended_at >= at - timedelta(hours=12))
            .order_by(Shift.ended_at.desc())
        ).scalars().first()  # fmt: skip
    if shift is None or not shift.bike_id or returned_since(session, shift) or never_got_bike(session, shift):
        return None
    return shift


def received(session: Session, shift: Shift) -> bool:
    return (
        session.execute(
            select(BikeCheck.id).where(BikeCheck.shift_id == shift.id, BikeCheck.kind == "receive").limit(1)
        ).scalar()
        is not None
    )


def _add_photos(session: Session, check: BikeCheck, paths: list[str], at: datetime) -> None:
    for path in paths:
        session.add(BikePhoto(bike_check_id=check.id, url=path, at=at))
    session.flush()


def record_return(
    session: Session,
    rider: Rider,
    shift: Shift,
    at: datetime,
    photos: list[str],
    battery_pct: int | None,
    *,
    note: str | None = None,
    actor: str = "rider",
    actor_id: str | None = None,
) -> BikeCheck:
    check = BikeCheck(bike_id=shift.bike_id, rider_id=rider.id, shift_id=shift.id, kind="return", at=at, note=note,
                      battery_pct=battery_pct, ok=True)  # fmt: skip
    session.add(check)
    session.flush()
    _add_photos(session, check, photos, at)
    log(session, "bike_returned", at, rider=rider, shift=shift, actor=actor, actor_id=actor_id, battery_pct=battery_pct,
        photos=len(photos), bike_check_id=check.id)  # fmt: skip
    return check


def record_receive(
    session: Session, rider: Rider, shift: Shift, at: datetime, *, ok: bool, note: str | None, photos: list[str]
) -> BikeCheck:
    before = last_return(session, shift.bike_id)
    check = BikeCheck(bike_id=shift.bike_id, rider_id=rider.id, shift_id=shift.id, kind="receive", at=at, ok=ok,
                      note=note, after_check_id=before.id if before else None)  # fmt: skip
    session.add(check)
    session.flush()
    _add_photos(session, check, photos, at)
    log(session, "bike_received", at, rider=rider, shift=shift, actor="rider", ok=ok, photos=len(photos),
        bike_check_id=check.id, after_check_id=check.after_check_id)  # fmt: skip
    return check


def report_problem(
    session: Session, rider: Rider, shift: Shift, at: datetime, note: str, photos: list[str]
) -> None:
    """A rider says something is wrong with the bike, when taking it or later. It is out of use
    until they say it's safe to ride, or the office sends /bike fixed."""
    if received(session, shift):
        check = BikeCheck(bike_id=shift.bike_id, rider_id=rider.id, shift_id=shift.id, kind="problem", at=at, ok=False,
                          note=note)  # fmt: skip
        session.add(check)
        session.flush()
        _add_photos(session, check, photos, at)
    else:
        record_receive(session, rider, shift, at, ok=False, note=note, photos=photos)
    bike = session.get(Bike, shift.bike_id)
    if bike.repair_since is None:
        bike.repair_since, bike.repair_note, bike.repair_by = at, note, f"rider:{rider.id}"
    log(session, "bike_problem", at, rider=rider, shift=shift, actor="rider", photos=len(photos))


def set_in_use(session: Session, bike: Bike, at: datetime, *, actor: str, actor_id: str | None = None,
               rider: Rider | None = None) -> None:  # fmt: skip
    bike.repair_since = bike.repair_note = bike.repair_by = None
    log(session, "bike_in_use", at, rider=rider, bike_id=bike.id, actor=actor, actor_id=actor_id)


def bike_intro(session: Session, shift: Shift) -> str:
    """What the rider is told about the bike they're taking."""
    text = f"🛵 Your bike this shift: *{bike_label(session, shift.bike_id)}*."
    before = last_return(session, shift.bike_id)
    if before is not None:
        by = session.get(Rider, before.rider_id)
        text += f"\nLast handed back by {by.name} at {local_time(before.at)}, battery {before.battery_pct}%."
    return text + "\n\nLook it over now: is everything as it should be?"


def holder(session: Session, bike_id: int, *, before: Shift | None = None) -> Shift | None:
    """The shift whose rider has this bike now, or None if it's at the office. The bike is with
    the rider of its latest shift (one cancelled with "Not working" doesn't count) until it is
    handed back: by the rider on WhatsApp, or recorded by the office (/bike back). With
    `before`: who had it before that shift started."""
    q = select(Shift).where(Shift.bike_id == bike_id)
    if before is not None:
        q = q.where(Shift.id != before.id, Shift.started_at <= before.started_at)
    recent = session.execute(q.order_by(Shift.started_at.desc(), Shift.id.desc()).limit(10)).scalars()
    for shift in recent:
        if shift.end_reason == "not_working" or never_got_bike(session, shift):
            continue
        return None if returned_since(session, shift) else shift
    return None


def never_got_bike(session: Session, shift: Shift) -> bool:
    """A shift that started while its bike was still with someone else, and whose rider hasn't
    checked the bike over since: they never had it, so they can't be holding it."""
    if not shift.bike_id or received(session, shift):
        return False
    return logged(session, "bike_wait", session.get(Rider, shift.rider_id), str(shift.id))


def return_due(shift: Shift) -> datetime | None:
    """When the bike of this shift should have been back: the shift's scheduled end, or when the
    office or rider ended it if that was earlier."""
    if shift.scheduled_end is None:
        return shift.ended_at
    # A shift the system closed (idle, end of day) is dated back to the last activity: that
    # isn't when the bike was due. Only an end someone chose (the office, the rider) is.
    if shift.ended_at is not None and shift.end_reason not in ("idle", "day_end"):
        return min(shift.scheduled_end, shift.ended_at)
    return shift.scheduled_end


def _finished_after(session: Session, rider: Rider, since: datetime) -> datetime | None:
    """When the rider finished (delivered, failed, or the job was taken off them) the last of the jobs
    they already had when `since` came: jobs taken later don't extend anything."""
    under_way = select(OrderEvent.order_id).where(
        OrderEvent.kind == EventKind.TRANSITION,
        OrderEvent.to_status == OrderStatus.ASSIGNED,
        OrderEvent.at < since,
    )
    return session.execute(
        select(func.max(OrderEvent.at)).where(
            OrderEvent.kind == EventKind.TRANSITION,
            or_(
                and_(
                    OrderEvent.actor == "rider",
                    OrderEvent.actor_id == str(rider.id),
                    OrderEvent.to_status.in_((OrderStatus.DELIVERED, OrderStatus.FAILED)),
                ),
                # Cancelled, handed back, or given to another rider.
                OrderEvent.data["from_rider_id"].astext == str(rider.id),
            ),
            OrderEvent.at >= since,
            OrderEvent.order_id.in_(under_way),
        )
    ).scalar()


def return_deadline(session: Session, shift: Shift) -> datetime | None:
    """When the bike must be back before the alerts start: RETURN_NUDGE_AFTER after the shift's
    end, or, for a rider who was still delivering then, RETURN_LEEWAY after the customer
    confirmed the last delivery (or it failed), whichever is later."""
    due = return_due(shift)
    if due is None:
        return None
    deadline = due + RETURN_NUDGE_AFTER
    finished = _finished_after(session, session.get(Rider, shift.rider_id), due)
    if finished is None:
        return deadline
    return min(max(deadline, finished + RETURN_LEEWAY), due + JOB_PAUSE_LIMIT + RETURN_LEEWAY)


def held_by_other(session: Session, shift: Shift) -> Shift | None:
    """When a rider starts on a bike someone else hasn't handed back: that someone's shift."""
    if not shift.bike_id:
        return None
    previous = holder(session, shift.bike_id, before=shift)
    return previous if previous is not None and previous.rider_id != shift.rider_id else None


def last_position(session: Session, rider: Rider) -> CheckIn | None:
    return (
        session.execute(
            select(CheckIn)
            .where(CheckIn.rider_id == rider.id, CheckIn.lat.is_not(None))
            .order_by(CheckIn.done_at.desc())
        )
        .scalars()
        .first()
    )


def missing_report(session: Session, shift: Shift, now: datetime) -> str:
    """Everything the office needs to give Spiro and the police, in one message."""
    from app import riders  # riders imports this module

    rider, bike = session.get(Rider, shift.rider_id), session.get(Bike, shift.bike_id)
    settings = get_settings()
    deadline = return_deadline(session, shift)
    lines = [
        f"🚨 {bike_label(session, bike.id)} POSSIBLY MISSING: not handed back "
        f"{int((now - deadline).total_seconds() // 60)} min after it was due ({local_time(deadline)}; "
        f"the shift ended {local_time(return_due(shift))}).",
        f"Rider: {rider.name}, {local_phone(rider.phone)}",
        f"NIN {rider.national_id or '-'} · permit {rider.permit_number or '-'}",
        f"Lives in: {rider.home_area or '-'}",
        f"Guarantor: {rider.guarantor_name or '-'}"
        + (f", {local_phone(rider.guarantor_phone)}" if rider.guarantor_phone else ""),
        f"Last activity on WhatsApp: {local_time(shift.last_activity_at)}",
    ]
    where = last_position(session, rider)
    if where is not None:
        lines.append(
            f"Last check-in: {local_time(where.done_at)} at https://maps.google.com/?q={where.lat},{where.lng}"
        )
    application = riders.latest_approved(session, rider.phone)
    if application is not None:
        lines.append(f"ID, selfie and LC1 letter: {riders.review_link(application)}")
    spiro = f"Spiro bike ID {bike.spiro_id}" if bike.spiro_id else "Spiro bike ID not recorded (/bike add to set it)"
    call = f"Call Spiro on {settings.spiro_emergency_phone}" if settings.spiro_emergency_phone else "Call Spiro"
    lines.append(f"\n{call} to locate and lock it: {spiro}.")
    lines.append(f"If it turns up: /bike back {bike.code}")
    return "\n".join(lines)


def codes_in_progress(session: Session, rider: Rider) -> list[str]:
    return list(
        session.execute(select(Order.code).where(Order.rider_id == rider.id, Order.status.in_(IN_PROGRESS))).scalars()
    )


def _watch_bikes(session: Session, now: datetime) -> None:
    """The escalation ladder for a bike not handed back by its deadline (return_deadline): the
    rider is told and the office informed (at the deadline), the office is told to call the rider
    and guarantor (+15 min), then gets the full "possibly missing" report (+45).

    A rider still delivering when the shift ends gets leeway: they're told to finish and bring
    the bike back within RETURN_LEEWAY of the customer's confirmation, and the alerts wait. Never
    more than JOB_PAUSE_LIMIT past the shift's end, though: a stuck order can't silence them."""
    for bike in session.execute(select(Bike).where(Bike.active.is_(True)).order_by(Bike.id)).scalars():
        shift = holder(session, bike.id)
        due = return_due(shift) if shift is not None else None
        if due is None or now < due + RETURN_NUDGE_AFTER:
            continue
        rider = session.get(Rider, shift.rider_id)
        key, label = str(shift.id), bike_label(session, bike.id)
        busy = codes_in_progress(session, rider)
        if busy and now < due + JOB_PAUSE_LIMIT:
            if not logged(session, "return_leeway", rider, key):
                codes = ", ".join(busy)
                outbox(session).text(
                    rider.phone,
                    f"Your shift ended at {local_time(due)}. Finish {codes}, then bring {label} back to the office "
                    f"within {_hours(RETURN_LEEWAY)} of the customer's code.",
                    optional=True,
                )
                notify_admins(session, f"⏱️ {rider.name} is still delivering {codes} after their shift. {label} is due "
                                       f"back within {_hours(RETURN_LEEWAY)} of that delivery.",
                              "delivering_after_shift", rider=rider, at=now)  # fmt: skip
                log(session, "return_leeway", now, rider=rider, shift=shift, key=key, orders=busy)
            continue
        deadline = return_deadline(session, shift)
        if now < deadline:
            continue
        late = now - deadline
        still = f" Their app still shows {', '.join(busy)} in progress." if busy else ""
        if not logged(session, "return_nudge", rider, key):
            outbox(session).buttons(
                rider.phone,
                f"Please bring {label} to the office now and hand it over: it was due back at {local_time(deadline)}.",
                [("r:off", "Hand over bike")],
                optional=True,
            )
            notify_admins(
                session, f"🛵 {rider.name} hasn't handed back {label} yet (due back {local_time(deadline)}).{still}",
                "bike_not_back", rider=rider, at=now,
            )
            log(session, "return_nudge", now, rider=rider, shift=shift, key=key)
        if late >= RETURN_CALL_AFTER and not logged(session, "return_call", rider, key):
            guarantor = (
                f" If they don't answer, call their guarantor {rider.guarantor_name}, "
                f"{local_phone(rider.guarantor_phone)}."
                if rider.guarantor_phone
                else ""
            )
            notify_admins(
                session,
                f"📞 {label} is {int(late.total_seconds() // 60)} min late back. "
                f"Call {rider.name} now: {local_phone(rider.phone)}.{guarantor}{still}",
                "bike_late_back", rider=rider, at=now,
            )
            log(session, "return_call", now, rider=rider, shift=shift, key=key)
        if late >= MISSING_AFTER and not logged(session, "bike_missing", rider, key):
            notify_admins(session, missing_report(session, shift, now) + (f"\n{still.strip()}" if still else ""),
                          "bike_missing", rider=rider, at=now)  # fmt: skip
            log(session, "bike_missing", now, rider=rider, shift=shift, key=key)


def _hours(span: timedelta) -> str:
    hours = span.total_seconds() / 3600
    return "1 hour" if hours == 1 else f"{hours:g} hours"


# --- Messages ----------------------------------------------------------------------------------

ARRIVAL_BUTTONS = [("r:here", "I'm at the office"), ("r:cant", "I can't come")]


def bike_code(session: Session, bike_id: int | None) -> str:
    bike = session.get(Bike, bike_id) if bike_id else None
    return bike.code if bike else ""


def cover_hint(code: str) -> str:
    """How the office gives the bike to someone else for this shift."""
    return f"\nTo give the bike to another rider for this shift: /startshift THEIR-PHONE {code}" if code else ""


def notify_admins(session: Session, text: str, kind: str | None = None, **about) -> None:
    """Tell the admins on WhatsApp. With a kind (app/office.NOTICES), it's also kept on the
    dashboard, tied to the rider, order or merchant given in `about`."""
    for phone in get_settings().admin_phone_list:
        outbox(session).text(phone, text)
    if kind is not None:
        from app import office

        office.record(session, kind, text, **about)


# --- The worker's watch, every 30 seconds ---------------------------------------------------------


def _rostered(session: Session) -> list[Rider]:
    return list(
        session.execute(
            select(Rider)
            .where(Rider.active.is_(True), Rider.rotation_group.is_not(None), Rider.privacy_accepted_at.is_not(None))
            .order_by(Rider.id)
        ).scalars()
    )


def _watch_roster(session: Session, now: datetime) -> None:
    """Before a rostered shift: a message with the "I'm at the office" and "I can't come" buttons.
    Before the collection deadline: a last call. At the deadline: the office is told the rider
    didn't come and the bike is free. Nothing to a rider who said they can't come, or who has
    already worked today (the office is told instead that their slot has no rider)."""
    for rider in _rostered(session):
        slot = slot_for(rider, kampala_date(now))
        if slot is None or _started_slot(session, rider, slot) or said_cant_come(session, rider, slot):
            continue
        if already_worked(session, rider, slot):
            if opens_at(slot) <= now < slot.end and not logged(session, "not_invited", rider, slot.key):
                notify_admins(
                    session,
                    f"ℹ️ {rider.name} is on the roster for the {slot.kind} shift ({local_time(slot.start)}-"
                    f"{local_time(slot.end)}) but already worked today, so we haven't asked them to come. "
                    "The shift has no rider yet." + cover_hint(bike_code(session, slot.bike_id)),
                    "shift_no_rider", rider=rider, at=now,
                )
                log(session, "not_invited", now, rider=rider, bike_id=slot.bike_id, key=slot.key)
            continue
        bike = bike_label(session, slot.bike_id)
        the_bike = bike or "your bike"
        hours = f"{local_time(slot.start)}-{local_time(slot.end)}"
        if opens_at(slot) <= now < slot.start and not logged(session, "shift_reminder", rider, slot.key):
            # Before the slot the previous rider normally still has the bike: state the usual deadline.
            deadline = slot.start + timedelta(minutes=get_settings().shift_collect_minutes)
            outbox(session).buttons(
                rider.phone,
                f"⏰ Your {slot.kind} shift starts at {local_time(slot.start)}. Collect {the_bike} by "
                f"{local_time(deadline)} at the latest.\n\nTap *I'm at the office* when you get there. "
                "That starts your shift.",
                ARRIVAL_BUTTONS,
                optional=True,
            ).use_template(
                templates.SHIFT_TODAY, slot.kind, hours, bike or "Your bike", local_time(deadline)
            )
            log(session, "shift_reminder", now, rider=rider, bike_id=slot.bike_id, key=slot.key)
        if now < slot.start:
            continue
        deadline = collect_by(session, slot, rider)
        if deadline == NO_DEADLINE:
            continue  # the bike is still out: nothing is expected of this rider yet
        if deadline - LAST_CALL <= now < deadline and not logged(session, "last_call", rider, slot.key):
            outbox(session).buttons(
                rider.phone,
                f"⚠️ Your {slot.kind} shift started at {local_time(slot.start)}. The latest to collect {the_bike} "
                f"is {local_time(deadline)}.",
                ARRIVAL_BUTTONS,
                optional=True,
            ).use_template(templates.SHIFT_TODAY, slot.kind, hours, bike or "Your bike", local_time(deadline))
            log(session, "last_call", now, rider=rider, bike_id=slot.bike_id, key=slot.key)
        if deadline <= now < slot.end and not logged(session, "no_show", rider, slot.key):
            notify_admins(
                session,
                f"⚠️ No-show: {rider.name} didn't collect {bike or 'their bike'} for the {slot.kind} shift by "
                f"{local_time(deadline)}. Call them on {local_phone(rider.phone)}.\n"
                f"To let them still take it: /startshift {local_phone(rider.phone).replace(' ', '')}"
                + cover_hint(bike_code(session, slot.bike_id)),
                "no_show", rider=rider, at=now,
            )
            log(session, "no_show", now, rider=rider, bike_id=slot.bike_id, key=slot.key)


def _last_day_end(now: datetime) -> datetime:
    end_hour = get_settings().shift_day_end_hour
    today = kampala_date(now)
    boundary = at_hour(today, end_hour)
    return boundary if now >= boundary else at_hour(today - timedelta(days=1), end_hour)


def _watch_open_shifts(session: Session, now: datetime) -> None:
    idle = timedelta(hours=get_settings().shift_idle_hours)
    shifts = list(session.execute(select(Shift).where(Shift.ended_at.is_(None)).order_by(Shift.id)).scalars())
    for shift in shifts:
        rider = session.get(Rider, shift.rider_id)
        ci = _last_check_in(session, shift)
        busy = jobs_in_progress(session, rider)
        if (
            ci is not None and ci.done_at is None and ci.reminded_at is None and ci.expires_at > now
            and now - ci.requested_at >= CHECKIN_REMINDER_AFTER
            and (ci.purpose == "during_shift" or not checked_in(session, rider, shift, now))
        ):  # fmt: skip
            outbox(session).text(rider.phone, "Reminder: " + check_in_prompt(ci), optional=True)
            ci.reminded_at = now
        _warn_shift_ending(session, rider, shift, now, busy)

        if busy:
            continue
        # A rostered shift isn't idle before its end: waiting at the office for jobs is work.
        rostered_running = shift.scheduled_end is not None and now < shift.scheduled_end
        if now - shift.last_activity_at >= idle and not rostered_running:
            end_shift(session, rider, shift, now, "idle", ended_at=shift.last_activity_at, actor="system")
            outbox(session).text(
                rider.phone,
                f"⚪ We closed your shift at {local_time(shift.ended_at)}, your last activity. "
                "Tap *Go on shift* to start again.",
                optional=True,
            )
            continue
        if shift.started_at < _last_day_end(now) <= now:
            end_shift(session, rider, shift, now, "day_end", ended_at=shift.last_activity_at, actor="system")
            continue
        _ask_location(session, rider, shift, ci, now)


def _warn_shift_ending(session: Session, rider: Rider, shift: Shift, now: datetime, busy: int) -> None:
    """When new jobs stop, before the end of a shift on a company bike: bring it back on time."""
    if not shift.bike_id or not near_shift_end(shift, now) or now >= shift.scheduled_end:
        return
    if never_got_bike(session, shift) or logged(session, "shift_ending", rider, str(shift.id)):
        return
    first = "Finish your delivery, then bring" if busy else "Please bring"
    outbox(session).buttons(
        rider.phone,
        f"⏱️ Your shift ends at {local_time(shift.scheduled_end)}, so no new jobs now. {first} "
        f"{bike_label(session, shift.bike_id)} back to the office and hand it over.",
        [("r:off", "Hand over bike")],
        optional=True,
    )
    log(session, "shift_ending", now, rider=rider, shift=shift, key=str(shift.id))


def _ask_location(session: Session, rider: Rider, shift: Shift, ci: CheckIn | None, now: datetime) -> None:
    """During a shift: a new location link every SHIFT_LOCATION_MINUTES, and the office is told of
    one that wasn't opened. Only between jobs (nobody should be opening links while riding)."""
    every = get_settings().shift_location_minutes
    if not every or ci is None or near_shift_end(shift, now):
        return
    if ci.done_at is None and (ci.purpose == "during_shift" or not checked_in(session, rider, shift, now)):
        sent = ci.reminded_at or ci.requested_at
        if now - sent >= LOCATION_MISSED_AFTER and not logged(session, "location_missed", rider, str(ci.id)):
            notify_admins(
                session,
                f"📍 {rider.name} hasn't opened the location link sent at {local_time(ci.requested_at)}. "
                f"Call them if you're worried: {local_phone(rider.phone)}.",
                "location_missed", rider=rider, at=now,
            )
            log(session, "location_missed", now, rider=rider, shift=shift, key=str(ci.id))
    if now - (ci.done_at or ci.requested_at) < timedelta(minutes=every):
        return
    purpose = "during_shift" if checked_in(session, rider, shift, now) else "shift_start"
    fresh = create_check_in(session, rider, shift, now, purpose)
    outbox(session).text(rider.phone, check_in_prompt(fresh), optional=True)


def watch(session: Session, now: datetime) -> None:
    _watch_roster(session, now)
    _watch_open_shifts(session, now)
    _watch_bikes(session, now)
