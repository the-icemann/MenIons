"""Admin commands over WhatsApp. Only phones in ADMIN_PHONES can use them, and only messages
starting with "/" are commands, so an admin can also be a merchant or rider on the same phone.
"""

from __future__ import annotations

import shlex
from collections.abc import Callable
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import billing, moveback, orders, parcels, plans, privacy, riders, shifts
from app.bots import effects
from app.bots import merchant as merchant_bot
from app.bots import rider as rider_bot
from app.bots.common import STATUS_LABELS, box, ctx, go, local_phone, ugx, when
from app.clock import kampala_date
from app.config import get_settings
from app.dashboard import activity
from app.events import InboundEvent
from app.models import (
    ROTATION_GROUPS,
    AdminAlert,
    ApplicationStatus,
    Bike,
    Conversation,
    FiscalDocument,
    FiscalKind,
    FiscalStatus,
    Merchant,
    MerchantStatus,
    Order,
    OrderEvent,
    OrderStatus,
    PlanRequest,
    PlanRequestStatus,
    RefundStatus,
    Rider,
    RiderApplication,
    RiderEvent,
    Role,
    Shift,
)
from app.orders import InvalidTransition, TransitionConditionFailed
from app.phones import InvalidPhone, normalize_phone
from app.plans import PlanError

S = OrderStatus

HELP = """*Admin commands*
/pending: payments waiting for approval
/approve REF: approve a payment sent by hand (add FDN CODE if the EFRIS receipt is already issued)
/reject REF
/fiscal: sales still waiting for their EFRIS FDN
/fdn REF FDN CODE: record URA's numbers (REF-CN for a credit note)
/refund REF reason: send a plan payment back (ends the plan)
/refund REF extra reason: send back a second payment
/reconcile: check payments, plans, EFRIS and receipts agree
/orders: open orders
/assign MNI-0001 0772123456: give a job to a rider, or move it to another one at any stage
/assign MNI-0001 0772123456 office: the same, when the parcel is at the office
/reschedule MNI-0001: put a job back in the queue (if it was collected, bring the parcel to the office first)
/cancel MNI-0001
/notdelivered MNI-0001 [unreachable|refused|wrong_address|other]: mark a delivery failed when the rider can't (no GPS, dead phone)
/unlock MNI-0001: reset wrong delivery codes
/riders
/applications: riders waiting for approval
/rider approve 0772123456  /rider reject 0772123456 reason
/rider add 0772123456 PERMIT NIN PLATE Name
/rider remove 0772123456
/bikes: each bike, its riders, and who has it now
/bike add EV-01 PLATE SPIRO-ID  /bike remove EV-01
/bike back EV-01 [battery%]: record a bike as back at the office (when the rider couldn't)
/roster: who rides which shift today and next fortnight
/roster 0772123456 EV-01 A: put a rider on a bike, rotation group A or B (A = day shift first)
/roster 0772123456 off: take a rider off the roster
/shifts [yesterday | 2026-12-01]: shifts, lateness, check-ins, handovers
/checkin waive 0772123456: excuse a rider from today's check-in
/startshift 0772123456: start a rider's rostered shift (with the bike) after the collection deadline
/startshift 0772123456 EV-01: have them cover the shift running now on that bike
/bike repair EV-01 what's wrong  /bike fixed EV-01: take a bike out of use, or back into it
/rider ownbike 0772123456 on|off: let a rider work on their own motorbike (only while OWN_BIKES_ALLOWED is on)
/endshift 0772123456: end a rider's shift
/merchants
/suspend 0772123456  /activate 0772123456
/mydata 0772123456: what we hold about a number
/forget 0772123456: delete it (receipts and payments are kept)
/alerts: latest alerts
/moveback DAYS: once back on the real number after the sandbox, add DAYS to every plan and tell all clients (asks to confirm)"""

TEST_HELP = "\n\n*Testing (not in production)*\n/as merchant | rider | customer | unknown | auto: which bot answers your normal messages"


class CommandError(Exception):
    pass


def is_command(text: str) -> bool:
    return text.startswith("/")


def _phone(raw: str) -> str:
    try:
        return normalize_phone(raw)
    except InvalidPhone:
        raise CommandError(f"{raw} is not a Ugandan mobile number") from None


def _order(session: Session, code: str) -> Order:
    order = session.execute(select(Order).where(Order.code == code.upper())).scalar_one_or_none()
    if order is None:
        raise CommandError(f"no order {code}")
    return order


def _request(session: Session, ref: str) -> PlanRequest:
    request = session.execute(select(PlanRequest).where(PlanRequest.momo_reference == ref.upper())).scalar_one_or_none()
    if request is None:
        raise CommandError(f"no payment request {ref}")
    return request


def _rider_by_phone(session: Session, raw: str) -> Rider:
    rider = session.execute(select(Rider).where(Rider.phone == _phone(raw))).scalar_one_or_none()
    if rider is None:
        raise CommandError(f"no rider with phone {raw}")
    return rider


def _merchant_by_phone(session: Session, raw: str) -> Merchant:
    merchant = session.execute(select(Merchant).where(Merchant.phone == _phone(raw))).scalar_one_or_none()
    if merchant is None:
        raise CommandError(f"no merchant with phone {raw}")
    return merchant


def _need(args: list[str], n: int, usage: str) -> None:
    if len(args) < n:
        raise CommandError(f"usage: {usage}")


# --- Commands --------------------------------------------------------------------------


def cmd_pending(session, admin, args, event):
    rows = (
        session.execute(
            select(PlanRequest).where(PlanRequest.status == PlanRequestStatus.PAYMENT_CLAIMED).order_by(PlanRequest.id)
        )
        .scalars()
        .all()
    )
    if not rows:
        return "No payments waiting."
    lines = []
    for r in rows:
        m = session.get(Merchant, r.merchant_id)
        lines.append(
            f"{r.momo_reference} · {m.shop_name} · {plans.get_plan(r.plan).name} · {ugx(r.amount_ugx)} · {local_phone(m.phone)}"
        )
    return "Payments claimed:\n" + "\n".join(lines) + "\n\n/approve REF FDN CODE"


def cmd_approve(session, admin, args, event):
    if not args:
        raise CommandError("usage: /approve REF  (or /approve REF FDN CODE). Send /pending to see references.")
    request = _request(session, args[0])
    if len(args) == 2:
        raise CommandError("give both the EFRIS FDN and the verification code, or neither")
    fdn, code = (args[1], args[2]) if len(args) >= 3 else (None, None)
    try:
        approval = plans.approve_plan_request(
            session, request, admin, event.received_at, efris_fdn=fdn, efris_verification_code=code
        )
    except PlanError as exc:
        raise CommandError(str(exc)) from None
    if approval is None:
        return f"{request.momo_reference} was already approved."
    return announce_payment_approval(session, approval, event.received_at)


def announce_payment_approval(session, approval: plans.Approval, at, *, review_link: bool = True) -> str:
    """After a hand payment is approved (on WhatsApp or the dashboard): tell the merchant,
    open their menu or say the shop is being reviewed, ask for the EFRIS FDN. Returns the
    summary for the admin."""
    request = approval.request
    merchant = session.get(Merchant, request.merchant_id)
    plan = plans.get_plan(request.plan)
    follows = "" if approval.receipt else "\n\nYour receipt with URA's EFRIS number follows shortly."
    if approval.receipt:
        effects.send_receipts(session, [approval.receipt], plan.name)
    efris = "" if approval.receipt else f"\nEFRIS still owed (within 24 hours): /fdn {request.momo_reference} <FDN> <code>"
    if not approval.receipt:
        billing.ask_admins_for_fdn(session, approval.fiscal)
    if approval.held:
        billing.tell_held_merchant(session, merchant, "🎉 Payment received!")
        where = f": {billing.review_link(merchant)}" if review_link else "."
        return (
            f"✅ Payment {request.momo_reference} recorded. {merchant.shop_name} is a new shop: its {plan.name} plan "
            f"starts when you approve the shop{where}{efris}"
        )
    # Straight into the menu, so the merchant can book right away.
    conversation = session.get(Conversation, merchant.phone) or Conversation(phone=merchant.phone, role="merchant")
    session.add(conversation)
    merchant_bot.show_menu(
        session, conversation, merchant, f"🎉 Payment received! {plans.start_message(approval.start)}{follows}", now=at
    )
    if approval.start.queued:
        plan_note = f"renewal of {plan.name} starts {when(approval.start.starts)}"
    else:
        plan_note = f"now on {plan.name}"
    if approval.receipt:
        return f"✅ Approved {request.momo_reference}: {merchant.shop_name} {plan_note}. Receipt {approval.receipt.number} sent."
    return f"✅ Approved {request.momo_reference}: {merchant.shop_name} {plan_note}.{efris}"


def cmd_fiscal(session, admin, args, event):
    rows = (
        session.execute(
            select(FiscalDocument).where(FiscalDocument.status == FiscalStatus.PENDING).order_by(FiscalDocument.id)
        )
        .scalars()
        .all()
    )
    if not rows:
        return "Every sale has its EFRIS FDN ✅"
    lines = []
    for doc in rows:
        request = session.get(PlanRequest, doc.plan_request_id)
        m = session.get(Merchant, request.merchant_id)
        kind = "credit note" if doc.kind == FiscalKind.CREDIT_NOTE else "e-receipt"
        lines.append(
            f"{doc.reference} · {kind} · {m.shop_name} · TIN {m.tin or 'none'} · {ugx(doc.amount_ugx)} · since {when(doc.created_at)}"
        )
    return "Waiting for EFRIS:\n" + "\n".join(lines) + "\n\n/fdn REF FDN CODE"


def cmd_fdn(session, admin, args, event):
    _need(args, 3, "/fdn REF FDN VERIFICATION-CODE")
    doc = session.execute(
        select(FiscalDocument).where(FiscalDocument.reference == args[0].upper())
    ).scalar_one_or_none()
    if doc is None:
        raise CommandError(f"nothing waiting for EFRIS under {args[0]}. Send /fiscal")
    try:
        receipt = billing.record_fdn(session, doc, args[1], args[2], admin, event.received_at)
    except billing.BillingError as exc:
        raise CommandError(str(exc)) from None
    billing.fdn_recorded(session, doc, receipt)
    if receipt is not None:
        return f"✅ FDN recorded for {doc.reference}. Receipt {receipt.number} sent to the shop."
    return f"✅ FDN recorded for {doc.reference}."


def cmd_refund(session, admin, args, event):
    _need(args, 2, "/refund REF reason  or  /refund REF extra reason")
    request = _request(session, args[0])
    extra = args[1].lower() == "extra"
    reason = " ".join(args[2:] if extra else args[1:])
    try:
        refund = billing.request_refund(session, request, reason, admin, event.received_at, extra=extra)
    except billing.BillingError as exc:
        raise CommandError(str(exc)) from None
    if refund.method == "manual":
        return f"↩️ Recorded: {request.momo_reference} refunded by hand ({ugx(refund.amount_ugx)})."
    if refund.status == RefundStatus.FAILED:
        return f"⚠️ pawaPay refused the refund ({refund.failure_code}). Nothing was sent."
    return f"↩️ Refund of {ugx(refund.amount_ugx)} for {request.momo_reference} sent to pawaPay. You'll be told when it's through."


def cmd_reconcile(session, admin, args, event):
    issues = billing.reconcile(session, event.received_at)
    if not issues:
        return "✅ Payments, plans, EFRIS and receipts all agree."
    return "⚠️ Needs attention:\n" + "\n".join(f"• {i}" for i in issues[:25])


def cmd_mydata(session, admin, args, event):
    _need(args, 1, "/mydata PHONE")
    return privacy.describe(session, _phone(args[0]))


def cmd_forget(session, admin, args, event):
    _need(args, 1, "/forget PHONE")
    try:
        return privacy.forget(session, _phone(args[0]), event.received_at)
    except privacy.ForgetRefused as exc:
        raise CommandError(str(exc)) from None


def cmd_reject(session, admin, args, event):
    _need(args, 1, "/reject REF")
    request = _request(session, args[0])
    try:
        plans.reject_plan_request(session, request, admin, event.received_at)
    except PlanError as exc:
        raise CommandError(str(exc)) from None
    return tell_payment_not_found(session, request)


def tell_payment_not_found(session, request: PlanRequest) -> str:
    """A claimed hand payment that never arrived (rejected on WhatsApp or the dashboard)."""
    merchant = session.get(Merchant, request.merchant_id)
    box(session).text(
        merchant.phone,
        f"We couldn't find your payment for reference {request.momo_reference}. "
        "Please check and try again, or call us. Send *menu* to choose a plan.",
    )
    return f"Rejected {request.momo_reference}; {merchant.shop_name} was told."


def cmd_orders(session, admin, args, event):
    rows = (
        session.execute(
            select(Order).where(Order.status.not_in((S.DELIVERED, S.CANCELLED))).order_by(Order.id).limit(30)
        )
        .scalars()
        .all()
    )
    if not rows:
        return "No open orders."
    lines = []
    for o in rows:
        m = session.get(Merchant, o.merchant_id)
        rider = session.get(Rider, o.rider_id).name if o.rider_id else "-"
        lines.append(f"{o.code} · {m.shop_name} → {o.customer_name} · {STATUS_LABELS[S(o.status)]} · rider {rider}")
    return "\n".join(lines)


def _transition(session, order, to, admin, data, event, done: str):
    try:
        side_effects = orders.transition(session, order, to, "admin", admin, data, at=event.received_at)
    except (InvalidTransition, TransitionConditionFailed) as exc:
        raise CommandError(f"{order.code}: {exc}") from None
    effects.run(session, side_effects, actor_phone=admin)
    return done


def cmd_assign(session, admin, args, event):
    _need(args, 2, "/assign MNI-0001 RIDER-PHONE  (add the word office if the parcel is there)")
    order, rider = _order(session, args[0]), _rider_by_phone(session, args[1])
    if order.status == S.BOOKED:
        raise CommandError(f"{order.code} has no delivery location yet: the customer must share it first")
    data = {"rider_id": rider.id}
    if len(args) > 2:
        if args[2].lower() != "office":
            raise CommandError("after the phone you can only add the word office")
        if order.collect_from is None and order.status not in (S.PICKED_UP, S.FAILED):
            raise CommandError(f"{order.code} hasn't left the shop yet, so the parcel can't be at the office")
        data["collect_from"] = orders.AT_OFFICE
    reply = _transition(session, order, S.ASSIGNED, admin, data, event, f"{order.code} assigned to {rider.name}.")
    if order.collect_from is not None:
        place, _, _ = effects.collect_point(session, order, session.get(Merchant, order.merchant_id))
        reply += f"\nParcel: {'already with them' if place.startswith('you ') else 'to collect from ' + place}."
        if order.collect_from != orders.AT_OFFICE:
            reply += f"\nIf it's at the office instead: /assign {order.code} {args[1]} office"
    if not rider.on_shift:
        reply += f"\n⚠️ {rider.name} isn't on shift."
    held, most = orders.jobs_held(session, rider.id), get_settings().max_jobs_per_rider
    if held > most:
        reply += f"\n⚠️ {rider.name} now has {held} jobs (usually {most} at most)."
    return reply


def cmd_reschedule(session, admin, args, event):
    _need(args, 1, "/reschedule MNI-0001")
    order = _order(session, args[0])
    return _transition(
        session, order, S.READY, admin, {}, event,
        f"{order.code} is back in the queue; riders were offered it."
        + (" Riders are told to collect it at the office." if order.status in (S.PICKED_UP, S.FAILED) else ""),
    )  # fmt: skip


def cmd_notdelivered(session, admin, args, event):
    """The rider couldn't check in or mark it themselves: the office marks the delivery failed.
    The parcel's way back starts as usual (the rider is asked to bring it to the office)."""
    _need(args, 1, "/notdelivered MNI-0001 [unreachable|refused|wrong_address|other]")
    order = _order(session, args[0])
    reason = args[1].lower() if len(args) > 1 else "other"
    if reason not in orders.FAIL_REASONS:
        raise CommandError(f"the reason is one of {', '.join(sorted(orders.FAIL_REASONS))}")
    reply = _transition(session, order, S.FAILED, admin, {"reason": reason, "by_office": True}, event,
                        f"{order.code} marked not delivered ({reason.replace('_', ' ')}). Review it and track the "
                        f"parcel back on the dashboard: {get_settings().public_base_url.rstrip('/')}/admin/orders/{order.id}")  # fmt: skip
    rider = session.get(Rider, order.rider_id) if order.rider_id else None
    if rider is not None:
        box(session).text(rider.phone, f"The office marked {order.code} as not delivered.")
        parcels.after_failure(session, order, rider)
    return reply


def cmd_cancel(session, admin, args, event):
    _need(args, 1, "/cancel MNI-0001")
    order = _order(session, args[0])
    carried = order.status in (S.PICKED_UP, S.FAILED) or order.collect_from is not None
    used = " The shop's drop stays used." if order.status in (S.PICKED_UP, S.FAILED) else ""
    note = f" The parcel must go back to the shop.{used}" if carried else ""
    return _transition(session, order, S.CANCELLED, admin, {}, event, f"{order.code} cancelled.{note}")


def cmd_unlock(session, admin, args, event):
    _need(args, 1, "/unlock MNI-0001")
    order = _order(session, args[0])
    orders.reset_drop_code_attempts(session, order, admin, event.received_at)
    if order.rider_id:
        rider = session.get(Rider, order.rider_id)
        box(session).buttons(rider.phone, f"🔓 {order.code} is unlocked. Ask the customer for the code again.",
                             [(f"dl:{order.id}", "Delivered"), (f"fl:{order.id}", "Couldn't deliver")])  # fmt: skip
    return f"{order.code} unlocked."


def _roster_label(session, rider: Rider) -> str:
    if rider.rotation_group is None:
        return "not rostered"
    bike = shifts.bike_label(session, rider.bike_id) or "no bike"
    return f"{bike}, group {rider.rotation_group}"


def cmd_riders(session, admin, args, event):
    rows = session.execute(select(Rider).order_by(Rider.id)).scalars().all()
    if not rows:
        return "No riders yet. They apply by sending *rider* to this number, or: /rider add 0772123456 ..."
    return "\n".join(
        f"{r.name} · {local_phone(r.phone)} · {'on shift' if r.on_shift else 'off shift'} · {_roster_label(session, r)}"
        f"{'' if r.active else ' · REMOVED'}"
        for r in rows
    )


def cmd_applications(session, admin, args, event):
    rows = session.execute(
        select(RiderApplication).where(RiderApplication.status == ApplicationStatus.SUBMITTED)
        .order_by(RiderApplication.id)
    ).scalars().all()  # fmt: skip
    if not rows:
        return "No rider applications waiting."
    return "Rider applications:\n" + "\n".join(
        f"{a.name} · {local_phone(a.phone)} · plate {a.plate or 'none'} · {when(a.submitted_at)}\n{riders.review_link(a)}"
        for a in rows
    ) + "\n\n/rider approve PHONE  or  /rider reject PHONE reason"


RIDER_ADD = (
    "/rider add PHONE PERMIT-NO NIN PLATE Name  (e.g. /rider add 0772123456 DL1234567 CM90001234ABCD UFA123B Musa K; "
    "PLATE - for a rider with no motorbike of their own)"
)
RIDER_USAGE = "/rider approve PHONE  /rider reject PHONE reason  /rider add PHONE PERMIT-NO NIN PLATE Name  /rider remove PHONE  /rider ownbike PHONE on|off"


def _decide(session, admin, action, phone, args, event):
    application = riders.open_application(session, phone)
    if application is None:
        raise CommandError(f"no application waiting from {local_phone(phone)}. Send /applications")
    try:
        if action == "approve":
            rider = riders.approve(session, application, admin, event.received_at)
        else:
            reason = " ".join(args[2:]).strip()
            if not reason:
                raise CommandError("give a reason: /rider reject PHONE reason (the applicant is told it)")
            riders.reject(session, application, admin, reason, event.received_at)
    except riders.ApplicationError as exc:
        raise CommandError(str(exc)) from None
    riders.tell_applicant(session, application, rider if action == "approve" else None)
    if action == "approve":
        return (
            f"✅ {rider.name} approved as a rider; documents recorded as checked by you.\n"
            f"Put them on the roster: /roster {local_phone(phone).replace(' ', '')} EV-01 A"
            + (f"\nOr let them use their own motorbike ({rider.plate}): "
               f"/rider ownbike {local_phone(phone).replace(' ', '')} on"
               if rider.plate and get_settings().own_bikes_allowed else "")
        )
    return f"Application from {application.name} turned down; they were told why."


def cmd_rider(session, admin, args, event):
    _need(args, 2, RIDER_USAGE)
    action, phone = args[0].lower(), _phone(args[1])
    if action in ("approve", "reject"):
        return _decide(session, admin, action, phone, args, event)
    rider = session.execute(select(Rider).where(Rider.phone == phone)).scalar_one_or_none()
    if action == "add":
        _need(args, 6, RIDER_ADD)
        permit, nin, plate = (riders.clean(a) for a in args[2:5])
        plate = None if plate in ("-", "NONE") else plate
        if not riders.PERMIT.match(permit):
            raise CommandError(f"{args[2]} doesn't look like a driving permit number. {RIDER_ADD}")
        if not riders.NIN.match(nin):
            raise CommandError(f"{args[3]} isn't a national ID number (NIN: 14 letters and digits). {RIDER_ADD}")
        if plate is not None and not riders.PLATE.match(plate):
            raise CommandError(f"{args[4]} isn't a Ugandan number plate (starts with U, like UFA123B). {RIDER_ADD}")
        name = " ".join(args[5:])
        if rider is None:
            rider = Rider(phone=phone, name=name, on_shift=False, active=True)
            session.add(rider)
        else:
            rider.name, rider.active = name, True
        rider.permit_number, rider.national_id, rider.plate = permit, nin, plate
        rider.documents_checked_at, rider.documents_checked_by = event.received_at, admin
        # Added with the plate of their own motorbike: they may ride it, while own bikes are allowed.
        rider.own_bike = plate is not None and get_settings().own_bikes_allowed
        session.flush()
        if rider.privacy_accepted_at is None:
            box(session).buttons(phone, rider_bot.privacy_notice(name), [("r:agree", "I agree")], optional=True)
        elif rider.own_bike:
            box(session).buttons(phone, f"You're registered as a Menions rider, {name}. 🛵", [("r:on", "Go on shift")],
                                 optional=True)  # fmt: skip
        else:
            box(session).text(phone, f"You're registered as a Menions rider, {name}. 🛵 The office will put you on "
                                     "the roster with one of our bikes.", optional=True)  # fmt: skip
        roster = "" if rider.own_bike else f"\nPut them on the roster: /roster {local_phone(phone).replace(' ', '')} EV-01 A"
        return (
            f"Rider {name} ({local_phone(phone)}{', ' + plate if plate else ''}) added; documents recorded as checked "
            "by you. They get a welcome if they've messaged us in the last 24 hours; otherwise ask them to send *hi*."
            + roster
        )
    if action == "ownbike":
        if rider is None:
            raise CommandError(f"no rider with phone {args[1]}")
        if len(args) < 3 or args[2].lower() not in ("on", "off"):
            raise CommandError("usage: /rider ownbike PHONE on  or  /rider ownbike PHONE off")
        allow = args[2].lower() == "on"
        if allow and not get_settings().own_bikes_allowed:
            raise CommandError(
                "Own motorbikes aren't allowed for now: every rider works on a company bike. "
                "To change that, set OWN_BIKES_ALLOWED=true on Railway first."
            )
        if allow and not rider.plate:
            raise CommandError(f"{rider.name} has no number plate recorded. Register it with {RIDER_ADD}")
        rider.own_bike = allow
        shifts.log(session, "own_bike_changed", event.received_at, rider=rider, actor="admin", actor_id=admin,
                   allowed=allow)  # fmt: skip
        if not allow:
            return f"{rider.name} gets jobs only on a company bike now."
        box(session).buttons(phone, f"🛵 You can now work on your own motorbike ({rider.plate}). Tap *Go on shift* when "
                                    "you start.", [("r:on", "Go on shift")], optional=True)  # fmt: skip
        return f"{rider.name} can work on their own motorbike ({rider.plate})."
    if action == "remove":
        if rider is None:
            raise CommandError(f"no rider with phone {args[1]}")
        shifts.end_shift(session, rider, shifts.open_shift(session, rider), event.received_at, "admin",
                         actor="admin", actor_id=admin)  # fmt: skip
        rider.active, rider.bike_id, rider.rotation_group = False, None, None
        return f"Rider {rider.name} removed (and taken off the roster)." + _release_jobs(session, admin, rider, event)
    raise CommandError(f"usage: {RIDER_USAGE}")


def _release_jobs(session, admin, rider: Rider, event) -> str:
    """A removed rider's jobs: those not collected go back to the other riders. For a parcel they
    have, the office decides."""
    q = select(Order).where(Order.rider_id == rider.id, Order.status.in_(shifts.IN_PROGRESS)).order_by(Order.id)
    back, carrying = [], []
    for order in session.execute(q).scalars().all():
        if order.status == S.ASSIGNED:
            _transition(session, order, S.READY, admin, {}, event, "")
            back.append(order.code)
        else:
            carrying.append(order.code)
    text = f"\nBack in the queue: {', '.join(back)}." if back else ""
    if carrying:
        text += (
            f"\n⚠️ They still have the parcel(s) for {', '.join(carrying)}. Call them on {local_phone(rider.phone)}, "
            f"then /assign {carrying[0]} PHONE (add office if the parcel is there)."
        )
    return text


def _bike(session, code: str) -> Bike:
    bike = session.execute(select(Bike).where(Bike.code == code.upper())).scalar_one_or_none()
    if bike is None:
        raise CommandError(f"no bike {code}. Send /bikes")
    return bike


def _custody(session, bike: Bike, now) -> str:
    shift = shifts.holder(session, bike.id)
    if shift is None:
        last = shifts.last_return(session, bike.id)
        if last is None:
            return "at the office"
        battery = f", {last.battery_pct}%" if last.battery_pct is not None else ""
        return f"at the office (handed back {when(last.at)}{battery})"
    rider = session.get(Rider, shift.rider_id)
    due = shifts.return_due(shift)
    if due is not None and now >= due:
        busy = shifts.codes_in_progress(session, rider)
        if busy and now < due + shifts.JOB_PAUSE_LIMIT:
            return f"with {rider.name}, still delivering {', '.join(busy)} after the shift (due back 1 h after it)"
        deadline = shifts.return_deadline(session, shift)
        if now < deadline:
            return f"with {rider.name}, shift over, due back by {shifts.local_time(deadline)}"
        return f"⚠️ NOT HANDED BACK by {rider.name} (due {when(deadline)})"
    return f"with {rider.name} since {shifts.local_time(shift.started_at)} ({shift.kind} shift)"


def cmd_bikes(session, admin, args, event):
    rows = session.execute(select(Bike).order_by(Bike.code)).scalars().all()
    if not rows:
        return "No bikes yet. Add one: /bike add EV-01 UFA123B SPIRO-ID"
    lines = []
    for bike in rows:
        riders_on = session.execute(
            select(Rider).where(Rider.bike_id == bike.id, Rider.active.is_(True)).order_by(Rider.rotation_group)
        ).scalars().all()  # fmt: skip
        who = ", ".join(f"{r.name} ({r.rotation_group})" for r in riders_on) or "no riders"
        spiro = f" · Spiro {bike.spiro_id}" if bike.spiro_id else " · no Spiro ID"
        state = "RETIRED" if not bike.active else _custody(session, bike, event.received_at)
        if bike.active and bike.repair_since is not None:
            state += f"\n   🔧 OUT OF USE since {when(bike.repair_since)}: {(bike.repair_note or '-')[:80]}"
        lines.append(f"*{bike.code}* · {bike.plate or 'no plate'}{spiro} · {who}\n   {state}")
    return "\n".join(lines)


BIKE_USAGE = (
    "/bike add CODE [PLATE] [SPIRO-ID]  /bike back CODE [BATTERY%]  /bike repair CODE what's wrong  /bike fixed CODE  "
    "/bike remove CODE"
)


def cmd_bike(session, admin, args, event):
    _need(args, 2, BIKE_USAGE)
    action, code = args[0].lower(), riders.clean(args[1])
    if action == "add":
        plate = riders.clean(args[2]) if len(args) > 2 else None
        if plate and not riders.PLATE.match(plate):
            raise CommandError(f"{args[2]} isn't a Ugandan number plate (starts with U, like UFA123B)")
        spiro_id = args[3].strip()[:40] if len(args) > 3 else None
        bike = session.execute(select(Bike).where(Bike.code == code)).scalar_one_or_none()
        if bike is None:
            bike = Bike(code=code, plate=plate, spiro_id=spiro_id, active=True)
            session.add(bike)
        else:
            bike.plate, bike.spiro_id, bike.active = plate or bike.plate, spiro_id or bike.spiro_id, True
        session.flush()
        shifts.log(session, "bike_added", event.received_at, bike_id=bike.id, actor="admin", actor_id=admin)
        missing = "" if bike.spiro_id else f"\nAdd its Spiro ID too, so it can be traced: /bike add {code} {bike.plate or 'PLATE'} SPIRO-ID"
        return f"Bike {code} saved. Put riders on it: /roster PHONE {code} A{missing}"
    if action == "back":
        bike = _bike(session, code)
        shift = shifts.holder(session, bike.id)
        if shift is None:
            return f"{bike.code} is already recorded as at the office."
        battery = None
        if len(args) > 2:
            raw = args[2].replace("%", "")
            if not (raw.isdigit() and 0 <= int(raw) <= 100):
                raise CommandError("the battery is a percentage from 0 to 100, like /bike back EV-01 45")
            battery = int(raw)
        rider = session.get(Rider, shift.rider_id)
        at = event.received_at
        shifts.record_return(session, rider, shift, at, [], battery, note="recorded by the office", actor="admin",
                             actor_id=admin)  # fmt: skip
        if shift.ended_at is None:
            shifts.end_shift(session, rider, shift, at, "handover", actor="admin", actor_id=admin)
            box(session).text(rider.phone, f"✅ The office recorded {bike.code} as handed back. ⚪ You're off shift.",
                              optional=True)  # fmt: skip
        rider_bot.bike_is_back(session, bike.id, returned_by=rider.id)
        return f"✅ {bike.code} recorded as back at the office (from {rider.name})."
    if action == "repair":
        bike, note = _bike(session, code), " ".join(args[2:]).strip()
        if not note:
            raise CommandError("say what's wrong: /bike repair EV-01 brakes")
        bike.repair_since, bike.repair_note, bike.repair_by = event.received_at, note[:500], admin
        shifts.log(session, "bike_out_of_use", event.received_at, bike_id=bike.id, actor="admin", actor_id=admin)
        for shift in _open_on(session, bike):
            rider = session.get(Rider, shift.rider_id)
            box(session).text(rider.phone, f"🔧 The office took {bike.code} out of use: {note[:300]}. No new jobs on it; "
                                           "please call them.", optional=True)  # fmt: skip
        return f"🔧 {bike.code} is out of use. When it's ready: /bike fixed {bike.code}"
    if action == "fixed":
        bike = _bike(session, code)
        if bike.repair_since is None:
            return f"{bike.code} isn't out for repair."
        shifts.set_in_use(session, bike, event.received_at, actor="admin", actor_id=admin)
        for shift in _open_on(session, bike):
            rider = session.get(Rider, shift.rider_id)
            if shifts.received(session, shift):
                box(session).text(rider.phone, f"✅ {bike.code} is fixed: you can take jobs again.", optional=True)
            elif shifts.held_by_other(session, shift) is None:
                box(session).buttons(rider.phone, "✅ It's fixed. " + shifts.bike_intro(session, shift),
                                     [("r:bike_ok", "✅ Bike is fine"), ("r:bike_bad", "⚠️ Report a problem")],
                                     optional=True)  # fmt: skip
        return f"✅ {bike.code} is back in use."
    if action == "remove":
        bike = _bike(session, code)
        bike.active = False
        for rider in session.execute(select(Rider).where(Rider.bike_id == bike.id)).scalars():
            rider.bike_id = rider.rotation_group = None
        shifts.log(session, "bike_retired", event.received_at, bike_id=bike.id, actor="admin", actor_id=admin)
        return f"Bike {code} retired; its riders are off the roster."
    raise CommandError(f"usage: {BIKE_USAGE}")


def _open_on(session, bike: Bike) -> list[Shift]:
    return list(session.execute(select(Shift).where(Shift.bike_id == bike.id, Shift.ended_at.is_(None))).scalars())


def _roster_today(session, now) -> str:
    today = kampala_date(now)
    rostered = session.execute(
        select(Rider).where(Rider.active.is_(True), Rider.rotation_group.is_not(None)).order_by(Rider.bike_id)
    ).scalars().all()  # fmt: skip
    if not rostered:
        return "Nobody is rostered yet. /roster PHONE EV-01 A"
    fortnight_end = today + timedelta(days=13 - (today - get_settings().rotation_start).days % 14)
    lines = [f"*Today, {today:%a %d %b}* (this rotation runs to {fortnight_end:%a %d %b})"]
    for kind in (shifts.DAY, shifts.EVENING):
        for rider in rostered:
            slot = shifts.slot_for(rider, today)
            if slot.kind == kind:
                lines.append(f"{kind.capitalize()} {shifts.local_time(slot.start)}-{shifts.local_time(slot.end)} · "
                             f"{shifts.bike_label(session, rider.bike_id) or 'no bike'} · {rider.name}")  # fmt: skip
    nxt = fortnight_end + timedelta(days=1)
    swaps = ", ".join(f"{r.name} → {shifts.rotation_kind(r.rotation_group, nxt)}" for r in rostered)
    lines.append(f"\nFrom {nxt:%a %d %b}: {swaps}")
    return "\n".join(lines)


def cmd_roster(session, admin, args, event):
    if not args:
        return _roster_today(session, event.received_at)
    rider = _rider_by_phone(session, args[0])
    if len(args) >= 2 and args[1].lower() == "off":
        rider.bike_id = rider.rotation_group = None
        shifts.log(session, "roster_changed", event.received_at, rider=rider, actor="admin", actor_id=admin,
                   group=None)  # fmt: skip
        after = " (can still work on their own motorbike)." if shifts.works_own_bike(rider) else ", so no shifts or jobs."
        return f"{rider.name} is off the roster{after}"
    _need(args, 3, "/roster PHONE BIKE A|B  or  /roster PHONE off")
    bike, group = _bike(session, args[1]), args[2].upper()
    if group not in ROTATION_GROUPS:
        raise CommandError("the group is A or B (A rides the day shift in the first fortnight)")
    if not bike.active:
        raise CommandError(f"{bike.code} is retired")
    taken = session.execute(
        select(Rider).where(Rider.bike_id == bike.id, Rider.rotation_group == group, Rider.id != rider.id,
                            Rider.active.is_(True))
    ).scalars().first()  # fmt: skip
    if taken is not None:
        raise CommandError(f"{taken.name} already has {bike.code} in group {group}. Move them first: "
                           f"/roster {local_phone(taken.phone).replace(' ', '')} off")  # fmt: skip
    rider.bike_id, rider.rotation_group = bike.id, group
    shifts.log(session, "roster_changed", event.received_at, rider=rider, bike_id=bike.id, actor="admin",
               actor_id=admin, group=group)  # fmt: skip
    slot = shifts.slot_for(rider, kampala_date(event.received_at))
    box(session).text(
        rider.phone,
        f"🗓️ You're on the roster: *{shifts.bike_label(session, bike.id)}*, {slot.kind} shift "
        f"({shifts.local_time(slot.start)}-{shifts.local_time(slot.end)}) for this fortnight, then you swap. "
        f"We'll message you here {get_settings().shift_early_minutes} minutes before each shift: tap *I'm at the "
        "office* when you arrive to start it.",
        optional=True,
    )
    return f"{rider.name}: {bike.code}, group {group}. Today: {slot.kind} shift."


def _day_arg(args, now):
    today = kampala_date(now)
    if not args or args[0].lower() == "today":
        return today
    if args[0].lower() == "yesterday":
        return today - timedelta(days=1)
    try:
        return date.fromisoformat(args[0])
    except ValueError:
        raise CommandError("usage: /shifts  /shifts yesterday  /shifts 2026-12-01") from None


def cmd_shifts(session, admin, args, event):
    day = _day_arg(args, event.received_at)
    rows = session.execute(select(Shift).where(Shift.day == day).order_by(Shift.started_at)).scalars().all()
    lines = [f"*Shifts {day:%a %d %b}*"]
    for shift in rows:
        rider = session.get(Rider, shift.rider_id)
        end = shifts.local_time(shift.ended_at) if shift.ended_at else "now"
        end_at = shift.ended_at or event.received_at
        delivered = session.execute(
            select(func.count(OrderEvent.id)).where(
                OrderEvent.actor == "rider", OrderEvent.actor_id == str(rider.id),
                OrderEvent.to_status == S.DELIVERED, OrderEvent.kind == "transition",
                OrderEvent.at >= shift.started_at, OrderEvent.at <= end_at,
            )
        ).scalar_one()  # fmt: skip
        hours = (end_at - shift.started_at).total_seconds() / 3600
        bike = shifts.bike_label(session, shift.bike_id)
        facts = [
            f"{rider.name} · {shift.kind}" + (f" · {bike}" if bike else ""),
            f"   {shifts.local_time(shift.started_at)}-{end} ({hours:.1f} h)"
            + (f" · {shift.late_minutes} min late" if shift.late_minutes else "")
            + (f" · ended: {shift.end_reason}" if shift.end_reason else ""),
            f"   check-in {'✅' if shifts.checked_in(session, rider, shift, shift.started_at) else '❌'}"
            f" · {delivered} delivered"
            + (f" · bike {'✅ received' if shifts.received(session, shift) else '❔ not confirmed'}"
               f" / {'✅ handed back' if shifts.returned_since(session, shift) else '❔ not handed back'}"
               if shift.bike_id else ""),
        ]  # fmt: skip
        lines.extend(facts)
    no_shows = session.execute(
        select(RiderEvent).where(RiderEvent.kind == "no_show", RiderEvent.data["key"].astext.startswith(day.isoformat()))
    ).scalars().all()  # fmt: skip
    for event_row in no_shows:
        rider = session.get(Rider, event_row.rider_id)
        started = any(s.rider_id == rider.id for s in rows)
        lines.append(f"⚠️ {rider.name}: {'late start' if started else 'no-show'} ({event_row.data['key'].split(':')[1]} shift)")
    absent = session.execute(
        select(RiderEvent).where(RiderEvent.kind == "cant_come", RiderEvent.data["key"].astext.startswith(day.isoformat()))
    ).scalars().all()  # fmt: skip
    for event_row in absent:
        rider = session.get(Rider, event_row.rider_id)
        if not any(s.rider_id == rider.id and s.kind == event_row.data["key"].split(":")[1] for s in rows):
            lines.append(f"🚫 {rider.name}: couldn't come ({event_row.data['key'].split(':')[1]} shift)")
    if len(lines) == 1:
        lines.append("No shifts.")
    return "\n".join(lines)


def cmd_checkin(session, admin, args, event):
    _need(args, 2, "/checkin waive PHONE")
    if args[0].lower() != "waive":
        raise CommandError("usage: /checkin waive PHONE")
    rider = _rider_by_phone(session, args[1])
    rider.checkin_waived_on = kampala_date(event.received_at)
    shifts.log(session, "check_in_waived", event.received_at, rider=rider, actor="admin", actor_id=admin)
    return f"{rider.name} is excused from checking in today."


def cmd_startshift(session, admin, args, event):
    _need(args, 1, "/startshift PHONE [BIKE]")
    rider, at = _rider_by_phone(session, args[0]), event.received_at
    if not rider.active or rider.privacy_accepted_at is None:
        raise CommandError(f"{rider.name} can't start yet (removed, or hasn't accepted the privacy notice)")
    if len(args) > 1:
        started = _cover(session, admin, rider, _bike(session, args[1]), at)
    else:
        started = shifts.convert_to_slot(session, rider, at, force=True)
        if started is None:
            if shifts.open_shift(session, rider) is not None:
                return f"{rider.name} is already on shift."
            if shifts.startable_slot(session, rider, at, force=True) is None and not shifts.works_own_bike(rider):
                raise CommandError(
                    f"{rider.name} isn't rostered now. Say which bike they take: "
                    f"/startshift {local_phone(rider.phone).replace(' ', '')} EV-01"
                )
            started = shifts.start_shift(session, rider, at, "admin", force_slot=True)
    rider_bot.announce_start(session, rider, started, can_undo=False)
    shift = started.shift
    late = f", {shift.late_minutes} min late" if shift.late_minutes else ""
    bike = shifts.bike_label(session, shift.bike_id)
    return f"Started {rider.name}'s {shift.kind} shift" + (f" on {bike}" if bike else "") + f"{late}."


def _cover(session, admin, rider: Rider, bike: Bike, at) -> shifts.Started:
    """Start the shift that's running now on this bike for a rider who isn't rostered on it."""
    if not bike.active or bike.repair_since is not None:
        raise CommandError(f"{bike.code} is {'out for repair' if bike.active else 'retired'}")
    current = shifts.open_shift(session, rider)
    if current is not None and current.kind != shifts.EXTRA:
        raise CommandError(f"{rider.name} is already on their {current.kind} shift. End it first: /endshift PHONE")
    slot = shifts.running_slot(bike, at)
    if slot is None:
        raise CommandError("there is no shift to cover now (outside the working day)")
    other = shifts.holder(session, bike.id)
    if other is not None and other.ended_at is None and other.rider_id != rider.id and at < other.scheduled_end:
        raise CommandError(f"{session.get(Rider, other.rider_id).name} is on shift with {bike.code} now")
    if current is not None:
        shifts.end_shift(session, rider, current, at, "admin", actor="admin", actor_id=admin)
    # Whoever was rostered on it now isn't expected any more: no last call, no no-show.
    for absent in session.execute(select(Rider).where(Rider.bike_id == bike.id, Rider.id != rider.id)).scalars():
        theirs = shifts.slot_for(absent, slot.day)
        if theirs is not None and theirs.kind == slot.kind and not shifts.said_cant_come(session, absent, theirs):
            shifts.log(session, "cant_come", at, rider=absent, bike_id=bike.id, actor="admin", actor_id=admin,
                       key=theirs.key, covered_by=rider.id)  # fmt: skip
    return shifts.start_shift(session, rider, at, "admin", cover=slot)


def cmd_endshift(session, admin, args, event):
    _need(args, 1, "/endshift PHONE")
    rider = _rider_by_phone(session, args[0])
    shift = shifts.open_shift(session, rider)
    if shift is None and not rider.on_shift:
        return f"{rider.name} isn't on shift."
    shifts.end_shift(session, rider, shift, event.received_at, "admin", actor="admin", actor_id=admin)
    box(session).text(rider.phone, "⚪ The office ended your shift.", optional=True)
    codes = shifts.codes_in_progress(session, rider)
    jobs = (
        f"\n⚠️ They still have {', '.join(codes)}. To give one to someone else: /assign {codes[0]} PHONE"
        if codes else ""
    )  # fmt: skip
    if shift is not None and shift.bike_id and shifts.holder(session, shift.bike_id) is shift:
        bike = session.get(Bike, shift.bike_id)
        return (
            f"{rider.name}'s shift ended. {bike.code} isn't recorded as handed back: if it's at the office, "
            f"/bike back {bike.code}. Otherwise the bike alerts start in 15 minutes.{jobs}"
        )
    return f"{rider.name}'s shift ended.{jobs}"


def cmd_merchants(session, admin, args, event):
    rows = session.execute(select(Merchant).order_by(Merchant.id).limit(40)).scalars().all()
    if not rows:
        return "No merchants yet."
    return "\n".join(
        f"{m.shop_name} · {local_phone(m.phone)} · {m.status} · {plans.CATALOGUE[m.plan].name if m.plan else 'no plan'}"
        f" · {m.drops_left if m.drops_left is not None else 0} drops"
        for m in rows
    )


def _set_status(session, args, status, usage):
    _need(args, 1, usage)
    merchant = _merchant_by_phone(session, args[0])
    merchant.status = status
    return f"{merchant.shop_name} is now {status}."


def cmd_suspend(session, admin, args, event):
    return _set_status(session, args, MerchantStatus.SUSPENDED, "/suspend PHONE")


def cmd_activate(session, admin, args, event):
    return _set_status(session, args, MerchantStatus.ACTIVE, "/activate PHONE")


def cmd_alerts(session, admin, args, event):
    rows = session.execute(select(AdminAlert).order_by(AdminAlert.id.desc()).limit(10)).scalars().all()
    if not rows:
        return "No alerts."
    out = []
    for a in rows:
        detail = ", ".join(f"{k}={v}" for k, v in (a.data or {}).items() if k != "text")
        out.append(f"#{a.id} {when(a.at)} · {a.kind} · {detail}"[:300])
    return "\n".join(out)


MOVEBACK_USAGE = "/moveback DAYS  (then /moveback DAYS confirm)"


def cmd_moveback(session, admin, args, event):
    """Back on the real number after the sandbox: extra plan days and a message to everyone."""
    _need(args, 1, MOVEBACK_USAGE)
    if not args[0].isdigit() or not 1 <= int(args[0]) <= moveback.MAX_DAYS:
        raise CommandError(f"DAYS must be a whole number from 1 to {moveback.MAX_DAYS}. {MOVEBACK_USAGE}")
    days = int(args[0])
    if (done := moveback.already_done(session)) is not None:
        raise CommandError(f"Already done ({done.value}). Running it again would add the days twice.")
    if len(args) < 2 or args[1].lower() != "confirm":
        p = moveback.preview(session, event.received_at, days)
        return (
            f"This adds {days} days to {p.extended} plans and messages {p.merchants} merchants and {p.riders} riders. "
            "Run it only once Railway is back on the real number, or nobody gets the message. "
            f"To go ahead: /moveback {days} confirm"
        )
    s = moveback.run(session, event.received_at, days, admin)
    return f"Done: {s.extended} plans now end {days} days later; {s.merchants} merchants and {s.riders} riders told."


def cmd_help(session, admin, args, event):
    return HELP + ("" if get_settings().env == "production" else TEST_HELP)


COMMANDS: dict[str, Callable] = {
    "help": cmd_help,
    "pending": cmd_pending,
    "approve": cmd_approve,
    "reject": cmd_reject,
    "fiscal": cmd_fiscal,
    "fdn": cmd_fdn,
    "refund": cmd_refund,
    "reconcile": cmd_reconcile,
    "mydata": cmd_mydata,
    "forget": cmd_forget,
    "orders": cmd_orders,
    "assign": cmd_assign,
    "reschedule": cmd_reschedule,
    "notdelivered": cmd_notdelivered,
    "cancel": cmd_cancel,
    "unlock": cmd_unlock,
    "riders": cmd_riders,
    "rider": cmd_rider,
    "applications": cmd_applications,
    "bikes": cmd_bikes,
    "bike": cmd_bike,
    "roster": cmd_roster,
    "shifts": cmd_shifts,
    "checkin": cmd_checkin,
    "startshift": cmd_startshift,
    "endshift": cmd_endshift,
    "merchants": cmd_merchants,
    "suspend": cmd_suspend,
    "activate": cmd_activate,
    "alerts": cmd_alerts,
    "moveback": cmd_moveback,
}

# Commands that only show something. Every other one goes in the dashboard's activity trace,
# with who sent it (also /mydata: reading someone's personal data is worth a trace).
LOOK_ONLY = frozenset({"help", "pending", "orders", "riders", "applications", "bikes", "shifts", "merchants",
                       "reconcile"})  # fmt: skip

AS_ROLES = {"merchant": Role.MERCHANT, "rider": Role.RIDER, "customer": Role.CUSTOMER, "unknown": Role.UNKNOWN}


def handle(session: Session, event: InboundEvent, conversation: Conversation, text: str) -> None:
    admin = conversation.phone
    try:
        parts = shlex.split(text[1:])
    except ValueError:
        parts = text[1:].split()
    name, args = (parts[0].lower(), parts[1:]) if parts else ("help", [])

    if name == "as":
        if get_settings().env == "production":
            reply = "/as is only for testing."
        elif not args or args[0].lower() not in (*AS_ROLES, "auto"):
            reply = "usage: /as merchant | rider | customer | unknown | auto"
        else:
            role = args[0].lower()
            values = {k: v for k, v in ctx(conversation).items() if k != "as_role"}
            conversation.context = values if role == "auto" else {**values, "as_role": role}
            go(conversation, None)
            reply = (
                f"Your normal messages now go to the {role} bot."
                if role != "auto"
                else "Back to normal: your role decides."
            )
        box(session).text(admin, reply)
        return

    command = COMMANDS.get(name)
    if command is None:
        box(session).text(admin, f"Unknown command /{name}. Send /help")
        return
    refused = None
    try:
        with session.begin_nested():
            reply = command(session, admin, args, event)
    except CommandError as exc:
        reply = refused = f"⚠️ {exc}"
    if name not in LOOK_ONLY:
        # A forgotten person's number shouldn't outlive them in the trace: only its end is kept.
        trace = f"/forget …{args[0][-3:]}" if name == "forget" and args else text
        activity.record_command(session, admin, trace, event.received_at, refused=refused)
    box(session).text(admin, reply)
