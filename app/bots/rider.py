"""Riders: shifts, accepting jobs, pickup and delivery with photos and the drop code.
Riders never handle the customer's money: payment is between merchant and customer.

Shifts (app/shifts.py): a rostered rider taps "I'm at the office" to start (with a GPS check-in
link, and a "Not working" button in case it was a mistake) or "I can't come"; confirms the state
of the bike they take, can report a problem with it at any time, and hands it back at the end with
photos and the battery level. A plain message never starts a shift."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import eta, orders, parcels, shifts
from app.bots import effects
from app.bots.common import box, choice_of, clear, ctx, go, is_reset, local_phone, short, step_of, text_of
from app.clock import kampala_date
from app.config import get_settings
from app.events import InboundEvent, MediaReceived
from app.messaging import save_media
from app.models import Bike, Conversation, Media, Merchant, Order, OrderStatus, Rider
from app.orders import DropCodeRejected, InvalidTransition, TransitionConditionFailed
from app.privacy import privacy_link

S = OrderStatus
# Photos of the parcel as the rider collects it: the record of what it was and its condition.
MIN_PICKUP_PHOTOS = 2
MAX_PICKUP_PHOTOS = 5
HAND_BACK_REASONS = [
    ("bike", "Problem with the bike"),
    ("shop_not_ready", "Shop closed or not ready"),
    ("too_far", "Too far or no time"),
    ("other", "Other reason"),
]
FAIL_REASONS = [
    ("unreachable", "Customer unreachable"),
    ("refused", "Customer refused"),
    ("wrong_address", "Wrong address"),
    ("other", "Other problem"),
]


# A button on a template sends back its own text instead of our id.
TEMPLATE_CHOICES = {label: button_id for button_id, label in shifts.ARRIVAL_BUTTONS}


def _rider(session: Session, phone: str) -> Rider:
    return session.execute(select(Rider).where(Rider.phone == phone)).scalar_one()


def _my_order(session: Session, rider: Rider, raw_id: str) -> Order | None:
    order = session.get(Order, int(raw_id)) if raw_id.isdigit() else None
    return order if order is not None and order.rider_id == rider.id else None


def privacy_notice(name: str) -> str:
    return (
        f"Welcome to Menions, {name}! 🛵\n\n"
        "Before your first job: we keep your name, phone number, driving permit and ID, "
        "and the photos you send of parcels. Shops and customers see your name and number while you "
        "carry their parcel. On shift we also keep your shift times, photos of the bike you hand back, "
        "and your location each time you open a check-in link (never in the background). "
        "Details: " + privacy_link() + "\n\nTap *I agree* to start."
    )


def _shift_line(session: Session, rider: Rider) -> str:
    if not rider.on_shift:
        return "⚪ You're off shift."
    shift = shifts.open_shift(session, rider)
    if shift is None or shift.kind == shifts.EXTRA:
        return "🟢 You're on shift."
    bike = shifts.bike_label(session, shift.bike_id)
    return f"🟢 You're on your {shift.kind} shift" + (f" on {bike}." if bike else ".")


def show_menu(session: Session, conversation: Conversation, rider: Rider, intro: str = "") -> None:
    clear(conversation)
    body = (intro + "\n\n" if intro else "") + f"Hi {rider.name}. {_shift_line(session, rider)}"
    shift = shifts.open_shift(session, rider)
    if shift is not None and shift.bike_id and shifts.received(session, shift):
        rows = [
            {"id": "r:jobs", "title": "My jobs"},
            {"id": "r:open", "title": "Available jobs"},
            {"id": "r:bike_bad", "title": "Problem with the bike", "description": "Breakdown, accident or damage"},
            {"id": "r:off", "title": "Go off shift", "description": "Hand the bike back at the office"},
        ]
        box(session).list(conversation.phone, body, "Menu", [{"title": "Your shift", "rows": rows}])
        return
    toggle = ("r:off", "Go off shift") if rider.on_shift else ("r:on", "Go on shift")
    box(session).buttons(conversation.phone, body, [toggle, ("r:jobs", "My jobs"), ("r:open", "Available jobs")])


def _available(session: Session, conversation: Conversation, rider: Rider, at=None) -> None:
    if at is not None and not shifts.can_get_offers(session, rider, at):
        show_menu(session, conversation, rider, _no_jobs_reason(session, rider, at))
        return
    ready = session.execute(select(Order).where(Order.status == S.READY).order_by(Order.id).limit(10)).scalars().all()
    if not ready:
        show_menu(session, conversation, rider, "No jobs waiting right now. We'll message you when one comes in.")
        return
    rows = []
    for order in ready:
        merchant = session.get(Merchant, order.merchant_id)
        rows.append({"id": f"acc:{order.id}", "title": order.code,
                     "description": short(f"{merchant.shop_name} → {order.customer_name} · {order.package}", 72)})  # fmt: skip
    box(session).list(
        conversation.phone, "Jobs waiting. Pick one to accept it:", "See jobs", [{"title": "Jobs", "rows": rows}]
    )


def _no_jobs_reason(session: Session, rider: Rider, at) -> str:
    shift = shifts.open_shift(session, rider)
    if shift is None:
        return "📍 Tap *Go on shift* and check in first to see and take jobs."
    if shifts.away_from_office(session, rider, shift, at):
        return "📍 Your check-in wasn't at the office. Open the newest link we sent you when you're there."
    if get_settings().checkin_mode == "strict" and not shifts.checked_in(session, rider, shift, at):
        return "📍 Check in first (the link we sent you) to see and take jobs."
    if shift.bike_id:
        bike = shifts.bike_label(session, shift.bike_id)
        if session.get(Bike, shift.bike_id).repair_since is not None:
            return f"🔧 {bike} is out of use until the office says it's fixed, so no jobs for now. Please call them."
        if shifts.waiting_for_bike(session, shift) and shifts.held_by_other(session, shift) is not None:
            return f"🛵 Waiting for {bike} to be handed back. We'll message you when it's here."
        if not shifts.received(session, shift):
            return f"🛵 Check {bike} over first: tap *Bike is fine* or *Report a problem*."
    elif not shifts.works_own_bike(rider):
        return "🛵 Menions riders work on our bikes only, and you have none for this shift, so no jobs. Please call the office."
    if shifts.hands_full(session, rider):
        return (
            f"You have {shifts.jobs_in_progress(session, rider)} jobs, the most you can hold at once. "
            "Finish one first (tap *My jobs*)."
        )
    return "Your shift is nearly over, so no new jobs. Finish what you have."


def _my_jobs(session: Session, conversation: Conversation, rider: Rider) -> None:
    mine = (
        session.execute(
            select(Order)
            .where(Order.rider_id == rider.id, Order.status.in_((S.ASSIGNED, S.PICKED_UP)))
            .order_by(Order.id)
        )
        .scalars()
        .all()
    )
    if not mine:
        show_menu(session, conversation, rider, "You have no jobs in progress.")
        return
    clear(conversation)
    for order in mine[:10]:
        merchant = session.get(Merchant, order.merchant_id)
        box(session).buttons(conversation.phone, effects.job_card(session, order, merchant), effects.job_buttons(order))


def _accept(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider, raw_id: str) -> None:
    order = session.get(Order, int(raw_id)) if raw_id.isdigit() else None
    if order is None:
        show_menu(session, conversation, rider)
        return
    if not rider.on_shift or not shifts.can_get_offers(session, rider, event.received_at):
        show_menu(session, conversation, rider, _no_jobs_reason(session, rider, event.received_at))
        return
    try:
        side_effects = orders.transition(session, order, S.ASSIGNED, "rider", rider.id, at=event.received_at)
    except (InvalidTransition, TransitionConditionFailed) as exc:
        if getattr(exc, "reason", "") == "too_many_jobs":
            show_menu(session, conversation, rider, _no_jobs_reason(session, rider, event.received_at))
            return
        taken = "you" if order.rider_id == rider.id else "another rider"
        show_menu(session, conversation, rider, f"{order.code} was already taken by {taken}.")
        return
    clear(conversation)
    # notify_rider_assigned sends this rider the job card with the next button.
    effects.run(session, side_effects)


def _hand_back(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider, choice: str) -> None:
    """"Can't do it", before collecting the parcel: the job goes back to the other riders."""
    _, raw_id, reason = (choice.split(":") + ["", ""])[:3]
    order = _my_order(session, rider, raw_id)
    if order is None:
        show_menu(session, conversation, rider)
        return
    if order.status != S.ASSIGNED:
        show_menu(session, conversation, rider, f"You already have the parcel for {order.code}. If you can't deliver "
                                                "it, tap *My jobs* → *Couldn't deliver*, or call the office.")  # fmt: skip
        return
    if choice.startswith("gb:"):
        rows = [{"id": f"gr:{order.id}:{key}", "title": title} for key, title in HAND_BACK_REASONS]
        box(session).list(rider.phone, f"Why can't you do {order.code}? We'll give it to another rider.",
                          "Choose reason", [{"title": "Reason", "rows": rows}])  # fmt: skip
        return
    try:
        side_effects = orders.transition(session, order, S.READY, "rider", rider.id, {"reason": reason},
                                         at=event.received_at)  # fmt: skip
    except (InvalidTransition, TransitionConditionFailed):
        show_menu(session, conversation, rider)
        return
    why = dict(HAND_BACK_REASONS)[reason].lower()
    effects.notify_admins(session, f"↩️ {rider.name} gave back {order.code}: {why}. It's been offered to other riders.",
                          "job_given_back", rider=rider, order=order, at=event.received_at)  # fmt: skip
    show_menu(session, conversation, rider, f"OK, {order.code} is no longer yours."
              + (" Report the problem with the bike too." if reason == "bike" else ""))  # fmt: skip
    effects.run(session, side_effects, actor_phone=rider.phone)


def _save_photo(session: Session, event: MediaReceived, order: Order, rider: Rider, kind: str) -> None:
    url = save_media(event.media_id, f"{order.code}-{kind}-{event.provider_message_id or ''}"[:120], event.media_url)
    session.add(Media(order_id=order.id, kind=kind, rider_id=rider.id, url=url, at=event.received_at))
    session.flush()


def _pickup_photos(session: Session, order: Order) -> int:
    """Pickup photos by the rider who has the job now (an earlier rider's don't count)."""
    return session.execute(
        select(func.count(Media.id)).where(
            Media.order_id == order.id, Media.kind == "pickup", Media.rider_id == order.rider_id
        )
    ).scalar_one()


def _collected(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider, order: Order) -> None:
    try:
        side_effects = orders.transition(session, order, S.PICKED_UP, "rider", rider.id, at=event.received_at)
    except (InvalidTransition, TransitionConditionFailed):
        show_menu(session, conversation, rider, f"{order.code} can't be marked picked up now.")
        return
    clear(conversation)
    box(session).buttons(
        rider.phone,
        f"✅ {order.code} picked up. Deliver to {order.customer_name}, {local_phone(order.customer_phone)}.",
        effects.job_buttons(order),
    )
    effects.run(session, side_effects, actor_phone=rider.phone)


def _photo_step(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider, step: str) -> None:
    phone, out = conversation.phone, box(session)
    order = _my_order(session, rider, str(ctx(conversation).get("order_id", "")))
    if order is None:
        show_menu(session, conversation, rider)
        return
    kind = "pickup" if step == "r:pickup_photo" else "delivery"
    if kind == "pickup" and choice_of(event) == "r:parcel_done" and _pickup_photos(session, order) >= MIN_PICKUP_PHOTOS:
        _collected(session, event, conversation, rider, order)
        return
    if not (isinstance(event, MediaReceived) and event.kind == "image"):
        out.text(phone, f"Please send a *photo* of the parcel for {order.code} (📎 or 📷).")
        return
    _save_photo(session, event, order, rider, kind)
    if kind == "pickup":
        count = _pickup_photos(session, order)
        if count < MIN_PICKUP_PHOTOS:
            out.text(phone, f"📷 Photo {count} saved. Send {MIN_PICKUP_PHOTOS - count} more, from another side.")
        elif count < MAX_PICKUP_PHOTOS:
            out.buttons(phone, f"📷 {count} photos saved. Send more (inside the bag, any damage), or tap *Done* to "
                               f"mark {order.code} as picked up.", [("r:parcel_done", "Done")])  # fmt: skip
        else:
            _collected(session, event, conversation, rider, order)
    else:
        go(conversation, "r:code", order_id=order.id)
        out.text(
            phone, f"📷 Photo saved. Now ask {order.customer_name} for their *4-digit delivery code* and type it here."
        )


def _code_step(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider) -> None:
    phone, out = conversation.phone, box(session)
    order = _my_order(session, rider, str(ctx(conversation).get("order_id", "")))
    if order is None:
        show_menu(session, conversation, rider)
        return
    if isinstance(event, MediaReceived) and event.kind == "image":
        _save_photo(session, event, order, rider, "delivery")
        out.text(phone, f"📷 Saved. Now type {order.customer_name}'s 4-digit delivery code.")
        return
    code = text_of(event).replace(" ", "")
    if not (code.isdigit() and len(code) == 4):
        out.text(phone, "Type the customer's 4-digit code, like 1234.")
        return
    try:
        side_effects = orders.transition(
            session, order, S.DELIVERED, "rider", rider.id, {"drop_code": code}, at=event.received_at
        )
    except DropCodeRejected as exc:
        # The wrong attempt is recorded; it must be committed, so nothing here raises.
        if exc.reason == "drop_code_locked":
            clear(conversation)
            out.text(
                phone,
                f"🔒 Too many wrong codes for {order.code}. The office has been told and will call you. Keep the parcel.",
            )
            effects.notify_admins(
                session,
                f"🔒 {order.code}: 3 wrong delivery codes from rider {rider.name}. Call the customer "
                f"({local_phone(order.customer_phone)}), then /unlock {order.code}",
            )
        else:
            attempts = orders.drop_code_attempts(session, order)
            out.text(
                phone,
                f"❌ That code is wrong ({attempts} of {orders.MAX_DROP_CODE_ATTEMPTS} tries). Ask the customer again and type it.",
            )
        return
    except (InvalidTransition, TransitionConditionFailed) as exc:
        if getattr(exc, "reason", "") == "delivery_photo_missing":
            go(conversation, "r:delivery_photo", order_id=order.id)
            out.text(phone, "Send a photo of the parcel at the customer first.")
            return
        show_menu(session, conversation, rider, f"{order.code} can't be marked delivered now.")
        return
    clear(conversation)
    show_menu(session, conversation, rider, f"🎉 {order.code} delivered. Well done!")
    effects.run(session, side_effects, actor_phone=phone)
    _after_delivery(session, rider, order, event.received_at, failed=False)


def _nearest_ready(session: Session, rider: Rider, after: Order) -> Order | None:
    """The waiting job whose pickup is nearest to where `after` was delivered."""
    ready = session.execute(select(Order).where(Order.status == S.READY).order_by(Order.id).limit(500)).scalars().all()

    def distance(order: Order) -> float:
        _, lat, lng = effects.collect_point(session, order, session.get(Merchant, order.merchant_id))
        if None in (after.drop_lat, after.drop_lng, lat, lng):
            return float("inf")
        return eta.distance_km(after.drop_lat, after.drop_lng, lat, lng)

    ready = [o for o in ready if rider.id not in orders.handed_back_by(session, o)]
    return min(ready, key=distance, default=None)


def _after_delivery(session: Session, rider: Rider, order: Order, at, *, failed: bool) -> None:
    """Once the customer confirms (or the delivery fails): after the shift has ended, when the
    bike is due back; otherwise the nearest waiting job, while the rider may still take jobs."""
    out = box(session)
    bike_shift = shifts.unreturned_shift(session, rider, at)
    due = shifts.return_due(bike_shift) if bike_shift is not None else None
    if due is not None and at >= due:
        if not shifts.jobs_in_progress(session, rider):
            deadline = shifts.return_deadline(session, bike_shift)
            out.buttons(
                rider.phone,
                f"Your shift ended at {shifts.local_time(due)}. Please bring "
                f"{shifts.bike_label(session, bike_shift.bike_id)} back to the office by "
                f"*{shifts.local_time(deadline)}* and hand it over.",
                [("r:off", "Hand over bike")],
            )
        return
    shift = shifts.open_shift(session, rider)
    if failed or shift is None or shifts.jobs_in_progress(session, rider):
        return
    if not shifts.can_get_offers(session, rider, at):
        if shifts.near_shift_end(shift, at):
            bike = shifts.bike_label(session, shift.bike_id)
            out.text(
                rider.phone,
                "That was your last job: no new jobs this close to the end of your shift."
                + (f" Bring {bike} back to the office at {shifts.local_time(shift.scheduled_end)}." if bike else ""),
            )
        return
    nxt = _nearest_ready(session, rider, order)
    if nxt is None:
        out.text(rider.phone, "No jobs waiting right now. We'll message you when one comes in.")
        return
    shop = session.get(Merchant, nxt.merchant_id)
    _, lat, lng = effects.collect_point(session, nxt, shop)
    located = None not in (order.drop_lat, order.drop_lng, lat, lng)
    out.buttons(
        rider.phone,
        f"➡️ Next job{' nearby' if located else ''}: {nxt.code}\n"
        + effects.offer_text(session, nxt, shop),
        [(f"acc:{nxt.id}", "Accept job")],
    )


def _fail(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider, choice: str) -> None:
    phone, out = conversation.phone, box(session)
    if choice.startswith("fl:"):
        order = _my_order(session, rider, choice[3:])
        if order is None:
            show_menu(session, conversation, rider)
            return
        if order.status == S.PICKED_UP and orders.arrival(session, order, rider.id) is None:
            parcels.ask_arrival(session, order, rider, event.received_at, before_failing=True)
            return
        rows = [{"id": f"fr:{order.id}:{key}", "title": title} for key, title in FAIL_REASONS]
        out.list(phone, f"Why couldn't you deliver {order.code}?", "Choose reason", [{"title": "Reason", "rows": rows}])
        return
    _, raw_id, reason = (choice.split(":") + ["", ""])[:3]
    order = _my_order(session, rider, raw_id)
    if order is None:
        show_menu(session, conversation, rider)
        return
    try:
        side_effects = orders.transition(
            session, order, S.FAILED, "rider", rider.id, {"reason": reason}, at=event.received_at
        )
    except (InvalidTransition, TransitionConditionFailed) as exc:
        if getattr(exc, "reason", "") == "arrival_missing":
            parcels.ask_arrival(session, order, rider, event.received_at, before_failing=True)
            return
        show_menu(session, conversation, rider, f"{order.code} can't be marked failed now.")
        return
    clear(conversation)
    box(session).text(phone, f"Noted: {order.code} not delivered.")
    parcels.after_failure(session, order, rider)
    effects.run(session, side_effects, actor_phone=phone)
    _after_delivery(session, rider, order, event.received_at, failed=True)


# --- Shifts and bikes -------------------------------------------------------------------------


def missed_text(session: Session, slot: shifts.Slot, rider: Rider) -> str:
    bike = shifts.bike_label(session, slot.bike_id) or "the bike"
    return (
        f"⏰ The latest to collect {bike} for your {slot.kind} shift was "
        f"{shifts.local_time(shifts.collect_by(session, slot, rider))}, "
        "so the shift wasn't started. Call the office: they can still start it for you."
    )


def announce_start(session: Session, rider: Rider, started: shifts.Started, *, can_undo: bool) -> None:
    """Tell the rider their shift started, ask for the check-in, and (rostered) about the bike."""
    shift, out = started.shift, box(session)
    what = "Shift" if shift.kind == shifts.EXTRA else f"{shift.kind.capitalize()} shift"
    bike = shifts.bike_label(session, shift.bike_id)
    lines = [f"🟢 {what} started at {shifts.local_time(shift.started_at)}" + (f" on {bike}." if bike else ".")]
    if shift.late_minutes:
        lines.append(f"You're {shift.late_minutes} min late.")
    if started.check_in is not None:
        lines.append("\n" + shifts.check_in_prompt(started.check_in))
    if can_undo:
        lines.append("\nNot working now? Tap *Not working*.")
        out.buttons(rider.phone, "\n".join(lines), [("r:notworking", "Not working")])
    else:
        out.text(rider.phone, "\n".join(lines))
    if shift.bike_id and not shifts.received(session, shift):
        other = shifts.held_by_other(session, shift)
        if other is not None:
            by, bike = session.get(Rider, other.rider_id), shifts.bike_label(session, shift.bike_id)
            out.text(rider.phone, f"⚠️ {bike} hasn't been handed back by {by.name} yet. The office has been told. "
                                  "Your shift counts from now; job offers start once you have the bike and have "
                                  "checked it. We'll message you the moment it's back.")  # fmt: skip
            shifts.notify_admins(session, f"⚠️ {rider.name} is starting their {shift.kind} shift but {bike} is "
                                          f"still with {by.name}, never handed back. Call {by.name}: "
                                          f"{local_phone(by.phone)}.", "bike_held_by_other", rider=by,
                                 at=shift.started_at)  # fmt: skip
            shifts.log(session, "bike_wait", shift.started_at, rider=rider, shift=shift, key=str(shift.id),
                       held_by_shift_id=other.id)  # fmt: skip
        elif session.get(Bike, shift.bike_id).repair_since is not None:
            out.text(rider.phone, f"🔧 {bike} is out for repair. The office has been told you're here: they'll give "
                                  "you another bike or message you when it's fixed.")  # fmt: skip
            shifts.notify_admins(session, f"🔧 {rider.name} is here for their {shift.kind} shift but {bike} is out for "
                                          f"repair.\n{_other_bike(rider, shift)}\n"
                                          f"Or once it's fixed: /bike fixed {shifts.bike_code(session, shift.bike_id)}",
                                 "bike_in_repair_rider_waiting", rider=rider, at=shift.started_at)  # fmt: skip
        else:
            out.buttons(rider.phone, shifts.bike_intro(session, shift),
                        [("r:bike_ok", "✅ Bike is fine"), ("r:bike_bad", "⚠️ Report a problem")])  # fmt: skip


def _other_bike(rider: Rider, shift) -> str:
    to = local_phone(rider.phone).replace(" ", "")
    return f"To move {rider.name} to another bike: /endshift {to}, then /startshift {to} BIKE"


def _next_shift_text(session: Session, rider: Rider, at) -> str:
    """For a rider with nothing to start now: when they can, or that they aren't rostered."""
    if rider.rotation_group is None:
        return "You have no bike or shifts yet. The office will put you on the roster and you'll get a message here."
    today = kampala_date(at)
    worked = shifts.already_worked(session, rider, shifts.slot_for(rider, today))
    intro = "You've already worked your shift today. Call the office if you want to do more.\n\n" if worked else ""
    for day in (today, today + timedelta(days=1)):
        slot = shifts.slot_for(rider, day)
        if day == today and (worked or shifts.said_cant_come(session, rider, slot)):
            continue
        if at < slot.start:
            when = "today" if day == today else "tomorrow"
            return (
                f"{intro}Your next shift is the {slot.kind} shift, {when} at {shifts.local_time(slot.start)}. "
                f"We'll message you at {shifts.local_time(shifts.opens_at(slot))}: tap *I'm at the office* when you arrive."
            )
    return "You have no shift to start now. Call the office if you think that's wrong."


def arrival_prompt(session: Session, conversation: Conversation, rider: Rider, slot: shifts.Slot) -> None:
    clear(conversation)
    bike = shifts.bike_label(session, slot.bike_id) or "your bike"
    box(session).buttons(
        rider.phone,
        f"Hi {rider.name}. Your {slot.kind} shift is {shifts.local_time(slot.start)}-{shifts.local_time(slot.end)} on "
        f"{bike}. Tap *I'm at the office* when you're there to start it.",
        shifts.ARRIVAL_BUTTONS,
    )


def _arrived(session: Session, conversation: Conversation, rider: Rider, at) -> None:
    """"I'm at the office": start the rostered shift, if it's time."""
    started = shifts.convert_to_slot(session, rider, at)
    if started is None and shifts.open_shift(session, rider) is not None:
        show_menu(session, conversation, rider, "You're already on shift.")
        return
    if started is None:
        missed = shifts.missed_collection(session, rider, at)
        if missed is not None:
            show_menu(session, conversation, rider, missed_text(session, missed, rider))
            return
        if shifts.startable_slot(session, rider, at) is None:
            show_menu(session, conversation, rider, _next_shift_text(session, rider, at))
            return
        started = shifts.start_shift(session, rider, at, "button")
    clear(conversation)
    announce_start(session, rider, started, can_undo=True)


def _cant_come(session: Session, conversation: Conversation, rider: Rider, at) -> None:
    slot = shifts.slot_for(rider, kampala_date(at))
    if shifts.open_shift(session, rider) is not None:
        show_menu(session, conversation, rider, "Your shift is already on. To stop, choose *Go off shift*.")
        return
    if slot is None or at >= slot.end or shifts.already_worked(session, rider, slot):
        show_menu(session, conversation, rider, _next_shift_text(session, rider, at))
        return
    if not shifts.said_cant_come(session, rider, slot):
        shifts.log(session, "cant_come", at, rider=rider, bike_id=slot.bike_id, actor="rider", key=slot.key)
        shifts.notify_admins(
            session,
            f"🚫 {rider.name} can't come for today's {slot.kind} shift ({shifts.local_time(slot.start)}-"
            f"{shifts.local_time(slot.end)}). Call them: {local_phone(rider.phone)}."
            + shifts.cover_hint(shifts.bike_code(session, slot.bike_id)),
            "cant_come", rider=rider, at=at,
        )  # fmt: skip
    clear(conversation)
    box(session).buttons(
        rider.phone,
        "OK, the office has been told you can't come today. If that changes, tap *I'm at the office* when you arrive.",
        shifts.ARRIVAL_BUTTONS[:1],
    )


def _not_working(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider) -> None:
    shift = shifts.open_shift(session, rider)
    if shifts.jobs_in_progress(session, rider):
        show_menu(session, conversation, rider, "You have jobs in progress, so your shift stays on. Tap *My jobs*.")
        return
    if shift is not None and (
        event.received_at - shift.started_at > shifts.NOT_WORKING_WINDOW or shifts.received(session, shift)
    ):
        box(session).buttons(
            rider.phone,
            f"Your shift has been on since {shifts.local_time(shift.started_at)}, so it can't be undone. "
            "To stop now, tap *Go off shift*" + (" and hand the bike back." if shift.bike_id else "."),
            [("r:off", "Go off shift")],
        )
        return
    if shift is not None:
        shifts.end_shift(session, rider, shift, event.received_at, "not_working", ended_at=shift.started_at)
        if shift.kind != shifts.EXTRA:
            bike = shifts.bike_label(session, shift.bike_id)
            shifts.notify_admins(session, f"⚠️ {rider.name} tapped *Not working* for their {shift.kind} shift"
                                          + (f": {bike} has no rider." if bike else "."),
                                 "not_working", rider=rider, at=event.received_at)  # fmt: skip
    show_menu(session, conversation, rider, "OK, not counted as a shift. Tap *Go on shift* when you arrive.")


def _go_off(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider) -> None:
    shift = shifts.open_shift(session, rider)
    busy = shifts.jobs_in_progress(session, rider)
    if busy:
        show_menu(session, conversation, rider,
                  f"You still have {busy} job(s) in progress. Finish or report them first (tap *My jobs*).")  # fmt: skip
        return
    bike_shift = shifts.unreturned_shift(session, rider, event.received_at)
    if bike_shift is not None:
        go(conversation, "r:bike_photos", photos=[])
        box(session).text(
            rider.phone,
            f"Before you go, hand back *{shifts.bike_label(session, bike_shift.bike_id)}* at the office.\n\n"
            "📷 Send photos of the bike as you bring it: front, back, both sides and the battery display. "
            "Then tap *Done*.",
        )
        return
    shifts.end_shift(session, rider, shift, event.received_at, "button")
    show_menu(session, conversation, rider, "⚪ You're off shift. No new job offers until you go back on.")


def _bike_photos(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider) -> None:
    phone, out, photos = rider.phone, box(session), list(ctx(conversation).get("photos", []))
    if choice_of(event) == "r:photos_done":
        if len(photos) < shifts.MIN_RETURN_PHOTOS:
            out.text(phone, f"Please send at least {shifts.MIN_RETURN_PHOTOS} photos of the bike first.")
            return
        go(conversation, "r:battery")
        out.text(phone, "🔋 What does the battery display show? Type the percentage, like 45.")
        return
    if not (isinstance(event, MediaReceived) and event.kind == "image"):
        out.buttons(phone, "Send *photos* of the bike (📎 → Camera), then tap *Done*.", [("r:photos_done", "Done")])
        return
    name = f"bike-return-r{rider.id}-{event.provider_message_id or ''}"
    photos.append(save_media(event.media_id, name[:120], event.media_url))
    go(conversation, "r:bike_photos", photos=photos)
    out.buttons(phone, f"📷 {len(photos)} photo(s) saved. Send more, or tap *Done*.", [("r:photos_done", "Done")])


def _battery(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider) -> None:
    raw = text_of(event).replace("%", "").strip()
    if not (raw.isdigit() and 0 <= int(raw) <= 100):
        box(session).text(rider.phone, "Type the battery percentage as a number from 0 to 100, like 45.")
        return
    at = event.received_at
    shift = shifts.unreturned_shift(session, rider, at)
    if shift is None:
        show_menu(session, conversation, rider)
        return
    photos = list(ctx(conversation).get("photos", []))
    shifts.record_return(session, rider, shift, at, photos, int(raw))
    if shift.ended_at is None:
        shifts.end_shift(session, rider, shift, at, "handover")
    bike_is_back(session, shift.bike_id, returned_by=rider.id)
    bike = shifts.bike_label(session, shift.bike_id)
    shifts.notify_admins(session, f"🔋 {bike} handed back by {rider.name} at {shifts.local_time(at)}: "
                                  f"battery {raw}%, {len(photos)} photos.", "bike_handed_back", rider=rider,
                         at=at)  # fmt: skip
    show_menu(session, conversation, rider, f"✅ {bike} handed back. ⚪ You're off shift. Thank you!")


def bike_is_back(session: Session, bike_id: int, returned_by: int | None = None) -> None:
    """A bike was handed back: the rider waiting for it checks it over, then gets job offers."""
    for shift in shifts.riders_waiting_for(session, bike_id, besides=returned_by):
        waiting = session.get(Rider, shift.rider_id)
        box(session).buttons(
            waiting.phone,
            "✅ It's back. " + shifts.bike_intro(session, shift),
            [("r:bike_ok", "✅ Bike is fine"), ("r:bike_bad", "⚠️ Report a problem")],
        )


def _bike_check(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider, choice: str) -> None:
    shift = shifts.open_shift(session, rider)
    if shift is None or not shift.bike_id or (choice == "r:bike_ok" and shifts.received(session, shift)):
        show_menu(session, conversation, rider)
        return
    if shifts.held_by_other(session, shift) is not None:
        show_menu(session, conversation, rider, _no_jobs_reason(session, rider, event.received_at))
        return
    if choice == "r:bike_ok":
        if session.get(Bike, shift.bike_id).repair_since is not None:
            show_menu(session, conversation, rider, _no_jobs_reason(session, rider, event.received_at))
            return
        shifts.record_receive(session, rider, shift, event.received_at, ok=True, note=None, photos=[])
        show_menu(session, conversation, rider, "👍 Noted: the bike is fine.")
        waiting = session.execute(select(Order.id).where(Order.status == S.READY).limit(1)).scalar()
        if waiting is not None and shifts.can_get_offers(session, rider, event.received_at):
            _available(session, conversation, rider)  # jobs that came in before they started
        return
    go(conversation, "r:bike_problem", photos=[])
    box(session).text(rider.phone, "If anyone is hurt, get help first and call the office.\n\n"
                                  "What's wrong with the bike? Type it here, and send a photo too if you can.")


def _bike_problem(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider) -> None:
    phone, out, photos = rider.phone, box(session), list(ctx(conversation).get("photos", []))
    shift = shifts.open_shift(session, rider)
    if shift is None or not shift.bike_id:
        show_menu(session, conversation, rider)
        return
    if isinstance(event, MediaReceived) and event.kind == "image":
        name = f"bike{shift.bike_id}-problem-r{rider.id}-{event.provider_message_id or ''}"
        photos.append(save_media(event.media_id, name[:120], event.media_url))
        go(conversation, "r:bike_problem", photos=photos)
        out.text(phone, "📷 Photo saved. Now type what's wrong.")
        return
    note = text_of(event)
    if len(note) < 3:
        out.text(phone, "Please type what's wrong with the bike.")
        return
    at_start = not shifts.received(session, shift)
    previous = shifts.last_return(session, shift.bike_id)
    shifts.report_problem(session, rider, shift, event.received_at, note[:500], photos)
    by = session.get(Rider, previous.rider_id).name if previous else "nobody recorded"
    busy = shifts.codes_in_progress(session, rider)
    shifts.notify_admins(
        session,
        f"⚠️ {shifts.bike_label(session, shift.bike_id)}: {rider.name} reports a problem "
        f"{'at the start of' if at_start else 'during'} their shift: "
        f"\"{note[:300]}\" ({len(photos)} photo(s)). "
        + (f"Last handed back by {by}." if at_start else f"Call them: {local_phone(rider.phone)}.")
        + (f"\nJobs in progress: {', '.join(busy)}. To give one to someone else: /assign {busy[0]} PHONE" if busy else "")
        + "\nNo new jobs on it until they say it's safe to ride.",
        "bike_problem", rider=rider, at=event.received_at,
    )
    go(conversation, "r:bike_safe")
    out.buttons(
        phone,
        "Thanks, the office has been told. Can you still ride it *safely*?",
        [("r:ride_ok", "Yes, it's safe"), ("r:ride_no", "No, not safe")],
    )


def _bike_safe(session: Session, event: InboundEvent, conversation: Conversation, rider: Rider, choice: str) -> None:
    """The answer to "can you still ride it safely?". Until a yes, the bike stays out of use."""
    shift = shifts.open_shift(session, rider)
    bike = session.get(Bike, shift.bike_id) if shift is not None and shift.bike_id else None
    if bike is None or bike.repair_by != f"rider:{rider.id}":  # answered already, or the office decides now
        show_menu(session, conversation, rider)
        return
    label = shifts.bike_label(session, bike.id)
    if choice == "r:ride_ok":
        shifts.set_in_use(session, bike, event.received_at, actor="rider", rider=rider)
        shifts.notify_admins(session, f"👍 {rider.name} says {label} is safe to ride and is carrying on.",
                             "bike_safe_after_report", rider=rider, at=event.received_at)  # fmt: skip
        show_menu(session, conversation, rider, "👍 Noted. Ride carefully.")
        return
    shifts.notify_admins(
        session,
        f"🔧 {label} is NOT safe to ride, says {rider.name}. It's out of use until /bike fixed {bike.code}.\n"
        f"Once it's back at the office: /bike back {bike.code}, then give {rider.name} another: "
        f"/startshift {local_phone(rider.phone).replace(' ', '')} BIKE",
        "bike_unsafe", rider=rider, at=event.received_at,
    )
    show_menu(session, conversation, rider, "Don't ride it. The office will call you about the bike and any parcel you have.")


def handle_rider(session: Session, event: InboundEvent, conversation: Conversation) -> None:
    rider = _rider(session, conversation.phone)
    phone, choice = conversation.phone, choice_of(event)
    choice = TEMPLATE_CHOICES.get(choice.replace("\u2019", "'"), choice)

    if not rider.active:
        box(session).text(phone, "Your rider account is not active. Please talk to the office.")
        return
    if rider.privacy_accepted_at is None:
        if choice == "r:agree":
            rider.privacy_accepted_at = event.received_at
            slot = shifts.startable_slot(session, rider, event.received_at)
            if slot is not None:
                arrival_prompt(session, conversation, rider, slot)
                return
            show_menu(session, conversation, rider, "👍 Thank you."
                      + (" Go on shift to get job offers." if shifts.works_own_bike(rider)
                         else " " + _next_shift_text(session, rider, event.received_at)))  # fmt: skip
            return
        box(session).buttons(phone, privacy_notice(rider.name), [("r:agree", "I agree")])
        return
    at = event.received_at
    shifts.touch(session, rider, at)
    slot = None if rider.on_shift else shifts.startable_slot(session, rider, at)
    if choice == "r:here" or (choice == "r:on" and slot is not None):
        _arrived(session, conversation, rider, at)
        return
    if choice == "r:cant":
        _cant_come(session, conversation, rider, at)
        return
    if rider.on_shift and choice not in ("r:off", "r:notworking"):
        fresh = shifts.ensure_check_in(session, rider, at)
        if fresh is not None:
            box(session).text(rider.phone, shifts.check_in_prompt(fresh))
    missed = None if rider.on_shift else shifts.missed_collection(session, rider, at)
    if choice == "r:on":
        if rider.on_shift and shifts.open_shift(session, rider) is not None:
            show_menu(session, conversation, rider, "You're already on shift.")
            return
        if missed is not None:
            show_menu(session, conversation, rider, missed_text(session, missed, rider))
            return
        if not shifts.works_own_bike(rider):
            show_menu(session, conversation, rider, _next_shift_text(session, rider, at))
            return
        announce_start(session, rider, shifts.start_shift(session, rider, at, "button"), can_undo=False)
        show_menu(session, conversation, rider, "Job offers will come here.")
        _available(session, conversation, rider, at)
        return
    if choice == "r:off":
        _go_off(session, event, conversation, rider)
        return
    if choice == "r:notworking":
        _not_working(session, event, conversation, rider)
        return
    if not choice and not step_of(conversation, "r:"):
        if slot is not None:
            arrival_prompt(session, conversation, rider, slot)
            return
        if missed is not None:
            show_menu(session, conversation, rider, missed_text(session, missed, rider))
            return
    if choice in ("r:ride_ok", "r:ride_no"):
        _bike_safe(session, event, conversation, rider, choice)
        return
    if choice in ("r:bike_ok", "r:bike_bad"):
        _bike_check(session, event, conversation, rider, choice)
        return
    if choice == "r:jobs":
        _my_jobs(session, conversation, rider)
        return
    if choice == "r:open":
        _available(session, conversation, rider, at)
        return
    if choice.startswith("acc:"):
        _accept(session, event, conversation, rider, choice[4:])
        return
    if choice.startswith(("pu:", "dl:")):
        order = _my_order(session, rider, choice[3:])
        if order is None:
            show_menu(session, conversation, rider)
            return
        if choice.startswith("pu:"):
            go(conversation, "r:pickup_photo", order_id=order.id)
            box(session).text(
                phone,
                f"📷 Before you leave, send at least {MIN_PICKUP_PHOTOS} photos of the parcel for {order.code}: the "
                "front and another side. Show any damage. They're our record of what you collected.",
            )
        else:
            go(conversation, "r:delivery_photo", order_id=order.id)
            box(session).text(
                phone, f"📷 Send a photo of the parcel at {order.customer_name}'s, before you hand it over."
            )
        return
    if choice.startswith(("arr:", "ret:")):
        order = _my_order(session, rider, choice[4:])
        if order is None:
            show_menu(session, conversation, rider)
        elif choice.startswith("arr:"):
            if order.status == S.PICKED_UP:
                parcels.ask_arrival(session, order, rider, at)
            else:
                show_menu(session, conversation, rider, f"{order.code} is no longer out for delivery.")
        else:
            parcels.ask_parcel_back(session, order, rider, at)
        return
    if choice.startswith(("gb:", "gr:")):
        _hand_back(session, event, conversation, rider, choice)
        return
    if choice.startswith(("fl:", "fr:")):
        _fail(session, event, conversation, rider, choice)
        return

    step = step_of(conversation, "r:")
    if step and not is_reset(event):
        if step == "r:bike_photos":
            _bike_photos(session, event, conversation, rider)
            return
        if step == "r:battery":
            _battery(session, event, conversation, rider)
            return
        if step == "r:bike_problem":
            _bike_problem(session, event, conversation, rider)
            return
        if step == "r:bike_safe":
            box(session).buttons(phone, "Can you still ride the bike *safely*?",
                                 [("r:ride_ok", "Yes, it's safe"), ("r:ride_no", "No, not safe")])  # fmt: skip
            return
        if step in ("r:pickup_photo", "r:delivery_photo"):
            _photo_step(session, event, conversation, rider, step)
            return
        if step == "r:code":
            _code_step(session, event, conversation, rider)
            return
    show_menu(session, conversation, rider)
