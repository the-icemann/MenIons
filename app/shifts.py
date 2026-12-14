"""Rider shifts: the roster, starting and ending shifts, GPS check-ins and bike handovers.

The working day (07:00-21:00 Kampala by default) splits at 14:00 into a day and an evening
shift. A rostered rider has a bike and a rotation group: group A rides the day shift in the
first fortnight from ROTATION_START and the evening shift in the next, group B the opposite.
Riders without a group work "extra" shifts whenever they choose.

A rider's message starts their shift: a rostered rider's from SHIFT_EARLY_MINUTES before it
until the collection deadline (SHIFT_COLLECT_MINUTES after the start: 08:30 and 15:30; later
only with /startshift), anyone else's during working hours. Never in quiet hours, and never again in a
slot the rider already ended themselves (the "Go on shift" button always works). Every
start asks for a GPS check-in through a one-time link (app/checkin.py).

Everything that happens is written to rider_events, the append-only activity trail.
Nothing here commits or sends: messages are queued on the session's outbox.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from sqlalchemy import exists, func, or_, select
from sqlalchemy.orm import Session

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
# Shifts ended by the rider's (or an admin's) own choice. A message doesn't restart those.
CHOSEN_ENDS = ("button", "handover", "not_working", "admin")
CHECKIN_VALID = timedelta(hours=3)
CHECKIN_REMINDER_AFTER = timedelta(minutes=5)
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


def _logged(session: Session, kind: str, rider: Rider, key: str) -> bool:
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
    """A message starts the rostered shift from this early."""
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


def startable_slot(session: Session, rider: Rider, at: datetime, *, force: bool = False) -> Slot | None:
    """The rostered slot a shift started now belongs to, or None (an extra shift, no bike).

    From SHIFT_EARLY_MINUTES before the slot until the collection deadline. After the deadline
    only if the rider collected the bike in this slot and still has it (a shift the system
    closed, coming back), or an admin forces it (/startshift). Cancelling with "Not working",
    handing the bike back or the office ending the shift all count as giving the bike up."""
    slot = slot_for(rider, kampala_date(at))
    if slot is None or not opens_at(slot) <= at < slot.end:
        return None
    if at < collect_by(session, slot, rider) or force or _collected(session, rider, slot):
        return slot
    return None


def missed_collection(session: Session, rider: Rider, at: datetime) -> Slot | None:
    """The slot whose bike the rider didn't collect in time, while it is still running."""
    slot = slot_for(rider, kampala_date(at))
    if slot is None or not collect_by(session, slot, rider) <= at < slot.end or _collected(session, rider, slot):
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


def _ended_by_choice(session: Session, rider: Rider, day: date, kind: str | None) -> bool:
    q = select(Shift.id).where(Shift.rider_id == rider.id, Shift.day == day, Shift.end_reason.in_(CHOSEN_ENDS))
    if kind is not None:
        q = q.where(Shift.kind == kind)
    return session.execute(q.limit(1)).scalar() is not None


def should_autostart(session: Session, rider: Rider, at: datetime) -> bool:
    """Does a message from this rider now start a shift?"""
    if rider.on_shift:
        return False
    if rider.rotation_group is not None:
        # Only in their own slot (from SHIFT_EARLY_MINUTES before it to the collection
        # deadline), whatever the hour.
        slot = startable_slot(session, rider, at)
        return slot is not None and not _ended_by_choice(session, rider, slot.day, slot.kind)
    if not is_working_hours(at):
        return False
    return not _ended_by_choice(session, rider, kampala_date(at), None)


@dataclass
class Started:
    shift: Shift
    check_in: CheckIn | None
    slot: Slot | None


def start_shift(
    session: Session, rider: Rider, at: datetime, source: str, *, check_in: bool = True, force_slot: bool = False
) -> Started:
    """Open a shift (or return the one already open). In the rider's rostered slot it is that
    slot's shift, with their bike; otherwise an extra shift without one."""
    existing = open_shift(session, rider)
    if existing is not None:
        rider.on_shift = True
        return Started(existing, None, None)
    slot = startable_slot(session, rider, at, force=force_slot)
    late = None
    if slot is not None:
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
    """A rostered rider on an extra shift when their own slot opens: the extra shift ends and
    the rostered one (with the bike) starts, so the slot isn't blocked or reported as a no-show."""
    shift = open_shift(session, rider)
    if shift is None or shift.kind != EXTRA or rider.rotation_group is None:
        return None
    slot = startable_slot(session, rider, at, force=force)
    if slot is None or _started_slot(session, rider, slot):
        return None
    end_shift(session, rider, shift, at, "button", actor="system")
    return start_shift(session, rider, at, "admin" if force else "message", force_slot=force)


def ensure_check_in(session: Session, rider: Rider, at: datetime) -> CheckIn | None:
    """In strict mode, a fresh check-in link for a rider on shift who hasn't checked in and has no
    link still valid (it expired, or the shift predates check-ins). None if nothing is needed."""
    if get_settings().checkin_mode != "strict":
        return None
    shift = open_shift(session, rider)
    if shift is None or checked_in(session, rider, shift, at):
        return None
    valid = session.execute(
        select(CheckIn.id).where(CheckIn.shift_id == shift.id, CheckIn.done_at.is_(None), CheckIn.expires_at > at)
    ).first()
    return None if valid else create_check_in(session, rider, shift, at)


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


def create_check_in(session: Session, rider: Rider, shift: Shift | None, at: datetime) -> CheckIn:
    ci = CheckIn(
        rider_id=rider.id,
        shift_id=shift.id if shift else None,
        purpose="shift_start",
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
    log(session, "check_in", at, rider=rider, shift=shift, actor="rider", check_in_id=ci.id,
        accuracy_m=round(accuracy_m) if accuracy_m is not None else None)  # fmt: skip
    if shift is not None and shift.ended_at is None and at > shift.last_activity_at:
        shift.last_activity_at = at
    return rider


def checked_in(session: Session, rider: Rider, shift: Shift | None, at: datetime) -> bool:
    if rider.checkin_waived_on == kampala_date(at):
        return True
    if shift is None:
        return False
    return (
        session.execute(
            select(CheckIn.id).where(CheckIn.shift_id == shift.id, CheckIn.done_at.is_not(None)).limit(1)
        ).scalar()
        is not None
    )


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
    return _logged(session, "bike_wait", rider, str(shift.id))


def can_get_offers(session: Session, rider: Rider, at: datetime) -> bool:
    """Whether a rider on shift is offered new jobs now."""
    shift = open_shift(session, rider)
    if get_settings().checkin_mode == "strict" and not checked_in(session, rider, shift, at):
        return False
    if waiting_for_bike(session, shift):
        return False
    return not near_shift_end(shift, at)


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
    return _logged(session, "bike_wait", session.get(Rider, shift.rider_id), str(shift.id))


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
    """When the rider finished (delivered, or failed and bringing back) the last of the jobs
    they already had when `since` came: jobs taken later don't extend anything."""
    under_way = select(OrderEvent.order_id).where(
        OrderEvent.kind == EventKind.TRANSITION,
        OrderEvent.to_status == OrderStatus.ASSIGNED,
        OrderEvent.at < since,
    )
    return session.execute(
        select(func.max(OrderEvent.at)).where(
            OrderEvent.kind == EventKind.TRANSITION,
            OrderEvent.actor == "rider",
            OrderEvent.actor_id == str(rider.id),
            OrderEvent.to_status.in_((OrderStatus.DELIVERED, OrderStatus.FAILED)),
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
            if not _logged(session, "return_leeway", rider, key):
                codes = ", ".join(busy)
                outbox(session).text(
                    rider.phone,
                    f"Your shift ended at {local_time(due)}. Finish {codes}, then bring {label} back to the office "
                    f"within {_hours(RETURN_LEEWAY)} of the customer's code.",
                    optional=True,
                )
                notify_admins(session, f"⏱️ {rider.name} is still delivering {codes} after their shift. {label} is due "
                                       f"back within {_hours(RETURN_LEEWAY)} of that delivery.")  # fmt: skip
                log(session, "return_leeway", now, rider=rider, shift=shift, key=key, orders=busy)
            continue
        deadline = return_deadline(session, shift)
        if now < deadline:
            continue
        late = now - deadline
        still = f" Their app still shows {', '.join(busy)} in progress." if busy else ""
        if not _logged(session, "return_nudge", rider, key):
            outbox(session).buttons(
                rider.phone,
                f"Please bring {label} to the office now and hand it over: it was due back at {local_time(deadline)}.",
                [("r:off", "Hand over bike")],
                optional=True,
            )
            notify_admins(
                session, f"🛵 {rider.name} hasn't handed back {label} yet (due back {local_time(deadline)}).{still}"
            )
            log(session, "return_nudge", now, rider=rider, shift=shift, key=key)
        if late >= RETURN_CALL_AFTER and not _logged(session, "return_call", rider, key):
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
            )
            log(session, "return_call", now, rider=rider, shift=shift, key=key)
        if late >= MISSING_AFTER and not _logged(session, "bike_missing", rider, key):
            notify_admins(session, missing_report(session, shift, now) + (f"\n{still.strip()}" if still else ""))
            log(session, "bike_missing", now, rider=rider, shift=shift, key=key)


def _hours(span: timedelta) -> str:
    hours = span.total_seconds() / 3600
    return "1 hour" if hours == 1 else f"{hours:g} hours"


# --- Messages ----------------------------------------------------------------------------------


def notify_admins(session: Session, text: str) -> None:
    for phone in get_settings().admin_phone_list:
        outbox(session).text(phone, text)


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
    """Before a rostered shift: a reminder. Before the collection deadline: a last call. At
    the deadline: the office is told the rider didn't come and the bike is free."""
    for rider in _rostered(session):
        slot = slot_for(rider, kampala_date(now))
        if slot is None or _started_slot(session, rider, slot):
            continue
        if rider.on_shift:
            started = convert_to_slot(session, rider, now)
            if started is not None:
                from app.bots.rider import announce_start  # the rider bot imports this module

                announce_start(session, rider, started, can_undo=False)
            continue
        bike = bike_label(session, slot.bike_id)
        the_bike = bike or "your bike"
        if opens_at(slot) <= now < slot.start and not _logged(session, "shift_reminder", rider, slot.key):
            # Before the slot the previous rider normally still has the bike: state the usual deadline.
            deadline = slot.start + timedelta(minutes=get_settings().shift_collect_minutes)
            outbox(session).text(
                rider.phone,
                f"⏰ Your {slot.kind} shift starts at {local_time(slot.start)}. Collect {the_bike} by "
                f"{local_time(deadline)} at the latest. Send any message when you're at the office to start.",
                optional=True,
            ).use_template(
                templates.SHIFT_REMINDER, slot.kind, local_time(slot.start), bike or "Your bike", local_time(deadline)
            )
            log(session, "shift_reminder", now, rider=rider, bike_id=slot.bike_id, key=slot.key)
        if now < slot.start:
            continue
        deadline = collect_by(session, slot, rider)
        if deadline == NO_DEADLINE:
            continue  # the bike is still out: nothing is expected of this rider yet
        if deadline - LAST_CALL <= now < deadline and not _logged(session, "last_call", rider, slot.key):
            outbox(session).text(
                rider.phone,
                f"⚠️ Your {slot.kind} shift started at {local_time(slot.start)}. The latest to collect {the_bike} "
                f"is {local_time(deadline)}: send any message when you arrive, or call the office if you can't come.",
                optional=True,
            )
            log(session, "last_call", now, rider=rider, bike_id=slot.bike_id, key=slot.key)
        if deadline <= now < slot.end and not _logged(session, "no_show", rider, slot.key):
            notify_admins(
                session,
                f"⚠️ No-show: {rider.name} didn't collect {bike or 'their bike'} for the {slot.kind} shift by "
                f"{local_time(deadline)}. Call them on {local_phone(rider.phone)}.\n"
                f"To let them still take it: /startshift {local_phone(rider.phone).replace(' ', '')}",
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
        ci = (
            session.execute(select(CheckIn).where(CheckIn.shift_id == shift.id).order_by(CheckIn.id.desc()))
            .scalars()
            .first()
        )
        if (
            ci is not None and ci.done_at is None and ci.reminded_at is None and ci.expires_at > now
            and now - ci.requested_at >= CHECKIN_REMINDER_AFTER and not checked_in(session, rider, shift, now)
        ):  # fmt: skip
            outbox(session).text(rider.phone, "Reminder: " + check_in_prompt(ci), optional=True)
            ci.reminded_at = now

        if jobs_in_progress(session, rider):
            continue
        # A rostered shift isn't idle before its end: waiting at the office for jobs is work.
        rostered_running = shift.scheduled_end is not None and now < shift.scheduled_end
        if now - shift.last_activity_at >= idle and not rostered_running:
            end_shift(session, rider, shift, now, "idle", ended_at=shift.last_activity_at, actor="system")
            outbox(session).text(
                rider.phone,
                f"⚪ We closed your shift at {local_time(shift.ended_at)}, your last activity. "
                "Send any message to start again.",
                optional=True,
            )
            continue
        if shift.started_at < _last_day_end(now) <= now:
            end_shift(session, rider, shift, now, "day_end", ended_at=shift.last_activity_at, actor="system")
            continue


def watch(session: Session, now: datetime) -> None:
    _watch_roster(session, now)
    _watch_open_shifts(session, now)
    _watch_bikes(session, now)
