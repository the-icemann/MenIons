"""Merchants: self-onboarding (unknown senders), plan purchase, booking, orders, cancelling."""

from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import billing, merchants, orders, payments, plans, service_area
from app.bots import apply, effects, shop_id, terms
from app.bots.common import (
    STATUS_LABELS,
    box,
    chat_link,
    choice_of,
    clear,
    ctx,
    go,
    is_reset,
    local_phone,
    short,
    step_of,
    text_of,
    ugx,
    when,
)
from app.clock import utcnow
from app.config import get_settings
from app.events import ContactShared, InboundEvent, LocationShared, MediaReceived
from app.messaging import Outgoing, save_media
from app.models import (
    EXPECTED_DAILY_DROPS,
    Actor,
    AreaCheck,
    Conversation,
    Deposit,
    Merchant,
    MerchantStatus,
    Order,
    OrderStatus,
    PlanRequest,
    PlanRequestStatus,
)
from app.orders import InvalidTransition, TransitionConditionFailed
from app.payments.base import GatewayError
from app.phones import InvalidPhone, normalize_phone
from app.privacy import discard_context_files
from app.signups import channel_note

S = OrderStatus
CANCELLABLE = (S.BOOKED, S.READY, S.ASSIGNED)
OPEN_FOR_CODE = (S.BOOKED, S.READY, S.ASSIGNED, S.PICKED_UP)  # the customer still needs their code

REFUSALS = {
    "no_plan": "You don't have a plan yet.",
    "plan_expired": "Your plan has ended.",
    "no_drops_left": "You've used all the drops on your plan.",
    "merchant_not_active": "Your account isn't active. Please contact us.",
}


def _merchant(session: Session, phone: str) -> Merchant | None:
    return session.execute(select(Merchant).where(Merchant.phone == phone)).scalar_one_or_none()


# --- Onboarding (unknown senders) ------------------------------------------------------


def handle_unknown(session: Session, event: InboundEvent, conversation: Conversation) -> None:
    phone = conversation.phone
    out = box(session)

    existing = _merchant(session, phone)
    if existing is not None and existing.status == MerchantStatus.SUSPENDED:
        contact = get_settings().company_phone
        out.text(phone, "Your Menions account is suspended." + (f" Please call us on {contact}." if contact else ""))
        return
    if existing is not None and existing.status == MerchantStatus.REJECTED:
        contact = get_settings().company_phone
        out.text(
            phone,
            f"Sorry, we couldn't approve {existing.shop_name}: {existing.review_note or 'it did not pass our checks'}."
            + (f" Questions? Call us on {contact}." if contact else ""),
        )
        return

    choice, text = choice_of(event), text_of(event)
    step = step_of(conversation, "onb:")

    if step in ("", "onb:welcome", "onb:terms") and apply.wants_to_apply(session, event, conversation):
        apply.handle(session, event, conversation)
        return
    if choice == "onb:no":
        discard_context_files(conversation)
        clear(conversation)
        out.text(phone, "No problem. Send *hi* any time you'd like to register your shop.")
        return
    agreed_before = bool(ctx(conversation).get("privacy_at"))
    if (
        choice == "onb:terms"
        or (choice == "onb:start" and step != "onb:terms" and not agreed_before)
        or (choice == "onb:restart" and not agreed_before)
    ):
        # Nobody registers without having been shown the terms and tapped *I agree* under them: not
        # with an old *Agree & register* button, nor *Start again* on an old summary.
        discard_context_files(conversation)
        clear(conversation)
        go(conversation, "onb:terms")
        _show_terms(out, phone)
        return
    if choice in ("onb:start", "onb:restart"):
        agreed = ctx(conversation).get("privacy_at") or event.received_at.isoformat()
        discard_context_files(conversation)
        clear(conversation)
        go(conversation, "onb:shop", privacy_at=agreed)
        out.text(phone, "Great! Let's set up your shop. It takes about a minute.\n\nWhat is your *shop's name*?")
        return
    if not step or (is_reset(event) and step != "onb:shop"):
        discard_context_files(conversation)
        clear(conversation)
        go(conversation, "onb:welcome")
        out.buttons(
            phone,
            "Hi 👋 Menions delivers parcels for shops in Kampala by boda, booked right here on WhatsApp.\n\n"
            "Would you like to register your shop? Tap *Register my shop*: we'll show you our terms first, "
            "what we keep and why, before you give us anything.\n\n"
            "Looking for work as a rider? Tap *Ride with us*." + channel_note(),
            [("onb:terms", "Register my shop"), ("app:apply", "Ride with us"), ("onb:no", "Not now")],
        )
        return

    if step == "onb:welcome":
        out.buttons(
            phone, "Tap *Register my shop* to begin.", [("onb:terms", "Register my shop"), ("onb:no", "Not now")]
        )
    elif step == "onb:terms":
        out.buttons(phone, terms.SHOP_AGREE, SHOP_AGREE_BUTTONS)
    elif step == "onb:shop":
        if not 2 <= len(text) <= 80:
            out.text(phone, "Please type your shop's name.")
            return
        go(conversation, "onb:owner", shop_name=text)
        out.text(phone, "The *owner's full name*?")
    elif step == "onb:owner":
        if not 2 <= len(text) <= 80:
            out.text(phone, "Please type your full name.")
            return
        go(conversation, "onb:sells", owner_name=text)
        out.text(phone, "What do you *sell*? (for example: clothes, phones, cakes)")
    elif step == "onb:sells":
        if not 2 <= len(text) <= 120:
            out.text(phone, "Tell us briefly what you sell.")
            return
        go(conversation, "onb:volume", sells=text)
        out.buttons(
            phone,
            "About how many deliveries do you send *a day*?",
            [(f"vol:{v}", f"{v} a day") for v in EXPECTED_DAILY_DROPS],
        )
    elif step == "onb:volume":
        volume = choice.removeprefix("vol:") if choice.startswith("vol:") else ""
        if volume not in EXPECTED_DAILY_DROPS:
            out.buttons(phone, "Please pick one:", [(f"vol:{v}", f"{v} a day") for v in EXPECTED_DAILY_DROPS])
            return
        go(conversation, "onb:pin", expected_daily_drops=volume)
        out.location_request(
            phone,
            "Where should riders pick up parcels? Tap *Send location* while you're at the shop " "(or 📎 → Location).",
        )
    elif step == "onb:pin":
        if not isinstance(event, LocationShared):
            out.location_request(phone, "Please share your shop's location: tap *Send location*, or 📎 → Location.")
            return
        area = service_area.check(event.lat, event.lng)
        if area.where == service_area.Where.OUTSIDE:
            out.location_request(
                phone,
                f"Sorry, that location is {area.distance_text} outside the area we serve: "
                f"{service_area.AREA_NAME}. We pick up from shops in that area only, for now.\n\n"
                "If your shop is in that area, share its location again while you're there.",
            )
            return
        go(conversation, "onb:landmark", lat=event.lat, lng=event.lng)
        out.text(
            phone,
            "📍 Got it. Now describe how a rider finds you: landmark, building, floor.\n"
            "For example: _Opposite Shell Kisementi, 1st floor, shop 12_",
        )
    elif step == "onb:landmark":
        if not 3 <= len(text) <= 200:
            out.text(phone, "Please type a short description of where your shop is.")
            return
        go(conversation, "onb:samples", landmark=text, photos=[])
        out.text(phone, SAMPLES_PROMPT)
    elif step == "onb:samples":
        photos = list(ctx(conversation).get("photos") or [])
        if isinstance(event, MediaReceived) and event.kind == "image":
            digits = phone.lstrip("+")
            path = save_media(event.media_id, f"shop-{digits}-sample-{event.provider_message_id or len(photos)}"[:120], event.media_url)
            photos.append(path)
            go(conversation, "onb:samples", photos=photos)
            if len(photos) < merchants.MAX_SAMPLE_PHOTOS:
                out.buttons(
                    phone,
                    f"📷 Got it ({len(photos)} of {merchants.MAX_SAMPLE_PHOTOS}). Send another, or tap *Done*.",
                    [("onb:samples_done", "Done")],
                )
                return
        elif choice != "onb:samples_done" or not photos:
            if photos:
                out.buttons(phone, "Send another product photo, or tap *Done*.", [("onb:samples_done", "Done")])
            else:
                out.text(phone, "Please send at least one *photo* of what you sell (📎 → Camera or Gallery).")
            return
        shop_id.start(session, conversation, "onb:id_")
    elif step.startswith("onb:id_"):
        if shop_id.step(session, event, conversation, "onb:id_"):
            go(conversation, "onb:confirm")
            _confirm_details(out, phone, ctx(conversation))
    elif step == "onb:confirm":
        if choice != "onb:confirm":
            out.buttons(phone, "Tap *Confirm* to register, or *Start again*.",
                        [("onb:confirm", "Confirm"), ("onb:restart", "Start again")])  # fmt: skip
            return
        c = ctx(conversation)
        if not c.get("id_photo"):  # registering when the ID questions came in
            shop_id.start(session, conversation, "onb:id_")
            return
        merchant = existing or Merchant(phone=phone)
        merchant.shop_name = c["shop_name"]
        merchant.owner_name = c["owner_name"]
        merchant.sells = c["sells"]
        merchant.expected_daily_drops = c["expected_daily_drops"]
        merchant.pickup_lat, merchant.pickup_lng = c["lat"], c["lng"]
        merchant.pickup_text = c["landmark"]
        merchant.sample_photos = [p for p in c.get("photos") or [] if isinstance(p, str)]
        shop_id.save(merchant, c, event.received_at)
        merchant.status = MerchantStatus.PENDING
        merchant.privacy_accepted_at = (
            datetime.fromisoformat(c["privacy_at"]) if c.get("privacy_at") else event.received_at
        )
        session.add(merchant)
        session.flush()
        clear(conversation)  # the photos now belong to the shop
        out.text(
            phone,
            f"✅ {merchant.shop_name} is registered. Last step: choose a delivery plan, or try us free. "
            "We check your shop first, and your plan (or free trial) starts when it's approved.",
        )
        show_plans(session, conversation, merchant)
        effects.notify_admins(
            session, f"🆕 New shop registered: {merchant.shop_name} ({merchant.sells}), {local_phone(phone)}."
        )


SHOP_AGREE_BUTTONS = [("onb:start", "I agree"), ("onb:no", "Not now")]


def _show_terms(out, phone: str) -> None:
    """The terms in full (app/bots/terms.py), then the *I agree* button."""
    for part in terms.shop_terms_messages():
        out.text(phone, part)
    out.buttons(phone, terms.SHOP_AGREE, SHOP_AGREE_BUTTONS)


SAMPLES_PROMPT = (
    f"📷 Now send up to {merchants.MAX_SAMPLE_PHOTOS} *photos of what you sell*: a few of your products, as they are in the shop. "
    "We check them before your shop goes live, so customers get what you promise. (📎 → Camera or Gallery)"
)


def _confirm_details(out, phone: str, c: dict) -> None:
    out.buttons(
        phone,
        "Please check:\n"
        f"Shop: {c['shop_name']}\nOwner: {c['owner_name']}\nSells: {c['sells']}\n"
        f"Deliveries a day: {c['expected_daily_drops']}\nPickup: {c['landmark']}\n"
        f"Product photos: {len(c.get('photos') or [])}\n{shop_id.summary(c, c['owner_name'])}\n"
        f"Phone: {local_phone(phone)}",
        [("onb:confirm", "Confirm"), ("onb:restart", "Start again")],
    )


# --- Plans -----------------------------------------------------------------------------


TRIAL_OFFER = (
    f"🎁 *New here? Try Menions free*: {plans.CATALOGUE[plans.TRIAL].drops} free deliveries to use within "
    f"{plans.TRIAL_DAYS} days. No payment. After that, a Weekly, Monthly or No-Expiry Bundle plan comes with "
    f"{plans.TRIAL_EXTRA_DROPS} extra drops if you buy it within {plans.TRIAL_EXTRA_DAYS} days of your trial ending.\n\n"
    "Or choose a paid plan below."
)


def show_plans(session: Session, conversation: Conversation, merchant: Merchant) -> None:
    if plans.can_take_trial(merchant):  # its own message: the plan list is full (10 rows)
        box(session).buttons(conversation.phone, TRIAL_OFFER, [("trial:start", "Try free")])
    recommended = plans.recommend_plan(merchant.expected_daily_drops) if merchant.expected_daily_drops else None
    period = {"day": "24 hours", "week": "7 days", "month": "1 month", "none": "never expires"}
    sections = []
    for title, keys in (
        ("Daily", ["daily_bronze", "daily_silver", "daily_gold"]),
        ("Weekly", ["weekly_bronze", "weekly_silver", "weekly_gold"]),
        ("Monthly", ["monthly_bronze", "monthly_silver", "monthly_gold"]),
        ("Bundle", ["bundle"]),
    ):  # 10 rows: WhatsApp's limit for one list
        rows = []
        for key in keys:
            plan = plans.CATALOGUE[key]
            star = " ⭐" if key == recommended else ""
            rows.append({
                "id": f"plan:{key}",
                "title": f"{plan.name}{star}",
                "description": f"{ugx(plan.price_ugx)} · {plan.drops} drops · {period[plan.period]}",
            })  # fmt: skip
        sections.append({"title": title, "rows": rows})
    body = "Choose a plan. Each delivery uses one drop."
    if recommended:
        body += f"\n\nFor {merchant.expected_daily_drops} deliveries a day we recommend *{plans.CATALOGUE[recommended].name}* ⭐"
    go(conversation, "plan:choose")
    box(session).list(conversation.phone, body, "See plans", sections)


def _trial_extra_note(merchant: Merchant, plan_key: str, at: datetime) -> str:
    """For a shop that took the free trial: the extra drops this plan comes with, or a nudge
    towards a plan that would get them. Empty once the offer is used or has lapsed."""
    plan = plans.get_plan(plan_key)
    extra = plans.trial_extra_due(merchant, plan, at)
    if extra:
        return f" 🎁 You also get {extra} extra drops for trying Menions: {plan.drops + extra} drops in all."
    deadline = plans.trial_extra_deadline(merchant)
    if deadline is not None and at <= deadline:
        return (
            f" A Weekly, Monthly or No-Expiry Bundle plan would come with {plans.TRIAL_EXTRA_DROPS} extra drops "
            f"(until {when(deadline)})."
        )
    return ""


def _payment_instructions(request: PlanRequest, merchant: Merchant) -> str:
    settings = get_settings()
    plan = plans.get_plan(request.plan)
    to = _momo_number(settings.momo_pay_number) or "our Mobile Money number"
    name = f" ({settings.momo_pay_name})" if settings.momo_pay_name else ""
    return (
        f"*{plan.name}*: {ugx(plan.price_ugx)} for {plan.drops} drops."
        f"{_trial_extra_note(merchant, plan.key, request.created_at or utcnow())}\n\n"
        f"1. Send {ugx(request.amount_ugx)} by Mobile Money (MTN or Airtel) to *{to}*{name}.\n"
        f"2. Use this as the reason/reference: *{request.momo_reference}*\n"
        "3. Tap *I've paid* below.\n\nWe check each payment by hand, and your plan starts as soon as we've confirmed it. "
        "Keep the Mobile Money confirmation SMS until then."
    )


def _momo_number(number: str) -> str:
    """MOMO_PAY_NUMBER as people dial it: '+256772130581', '256772130581' or '0772130581' -> '0772 130581'."""
    digits = "".join(c for c in number if c.isdigit())
    if digits.startswith("256") and len(digits) == 12:
        return local_phone("+" + digits)
    if digits.startswith("0") and len(digits) == 10:
        return local_phone("+256" + digits[1:])
    return number.strip()


def _start_note(merchant: Merchant, plan_key: str, at: datetime) -> str:
    """When the plan being bought would start, what happens to the current one, and any extra
    drops for a shop that took the free trial."""
    return _when_it_starts(merchant, plan_key, at) + _trial_extra_note(merchant, plan_key, at)


def _when_it_starts(merchant: Merchant, plan_key: str, at: datetime) -> str:
    left = merchant.drops_left or 0
    if not plans.plan_active(merchant, at) or left <= 0:
        return "your plan starts straight away."
    current = plans.get_plan(merchant.plan)
    if current.key == plans.TRIAL:
        return (
            f"it starts straight away and ends your free trial: its {left} unused free "
            f"drop{'s' if left != 1 else ''} will expire."
        )
    if merchant.plan == plan_key:
        if plans.never_ends(merchant.plan_ends):
            return f"it starts when you use up your current {left} drops. Nothing is lost."
        return (
            f"it starts when your current {current.name} ends on {when(merchant.plan_ends)}, or sooner if you use "
            f"up your {left} drops. Nothing is lost."
        )
    return (
        f"it starts straight away and replaces your {current.name}: its {left} unused drops will expire. "
        f"To keep them, renew {current.name} instead."
    )


def _ask_to_pay(session: Session, conversation: Conversation, merchant: Merchant, request: PlanRequest) -> None:
    plan = plans.get_plan(request.plan)
    go(conversation, "plan:pay", request_id=request.id)
    box(session).buttons(
        conversation.phone,
        f"*{plan.name}*: {ugx(plan.price_ugx)} for {plan.drops} drops.\n\n"
        f"We'll send a payment request to *{local_phone(merchant.phone)}* (MTN or Airtel). "
        f"Approve it with your Mobile Money PIN and {_start_note(merchant, plan.key, request.created_at or _now(conversation))}",
        [(f"pay:{request.id}", "Pay from this phone"), (f"paynum:{request.id}", "Another number"),
         ("plan:change", "Change plan")],
    )  # fmt: skip


def _show_manual(session: Session, conversation: Conversation, request: PlanRequest) -> None:
    go(conversation, "plan:manual", request_id=request.id)
    merchant = session.get(Merchant, request.merchant_id)
    box(session).buttons(conversation.phone, _payment_instructions(request, merchant),
                         [(f"paid:{request.id}", "I've paid"), ("plan:change", "Change plan")])  # fmt: skip


def _show_waiting(session: Session, conversation: Conversation, deposit) -> None:
    text, buttons = billing.waiting_message(deposit)
    box(session).buttons(conversation.phone, text, buttons)


def _pay(
    session: Session,
    event: InboundEvent,
    conversation: Conversation,
    merchant: Merchant,
    request: PlanRequest,
    payer: str,
) -> None:
    """Start a payment from `payer`, a phone named by the button or typed: never remembered."""
    phone, out = conversation.phone, box(session)
    try:
        started = billing.start_deposit(session, request, payer, event.received_at)
    except billing.BillingError:
        out.text(phone, f"That payment request is already {request.status.lower()}. Send *menu* to see your options.")
        return
    go(conversation, "plan:paying", request_id=request.id)
    if started.failure_code is None:
        return  # the PIN-prompt message follows once pawaPay has it (billing.send_queued_deposits)
    if started.failure_code == "PAYMENT_IN_PROGRESS":
        _show_waiting(session, conversation, started.deposit)
        return
    out.buttons(phone, f"❌ {billing.failure_text(started.failure_code)}", billing.retry_buttons(request))


def _own_request(session: Session, merchant: Merchant, raw_id: str) -> PlanRequest | None:
    request = session.get(PlanRequest, int(raw_id)) if raw_id.isdigit() else None
    return request if request is not None and request.merchant_id == merchant.id else None


def _own_deposit(session: Session, merchant: Merchant, raw_id: str) -> Deposit | None:
    deposit = session.get(Deposit, int(raw_id)) if raw_id.isdigit() else None
    if deposit is None or _own_request(session, merchant, str(deposit.plan_request_id)) is None:
        return None
    return deposit


def _supersede_unpaid(session: Session, merchant: Merchant, keep: PlanRequest | None, at: datetime) -> None:
    """Only the newest plan choice can be paid by PIN prompt: an older one paid later would
    replace the plan and charge twice. (A payment already under way blocks new choices.)
    keep=None (the shop took the free trial instead) supersedes them all."""
    for old in session.execute(
        select(PlanRequest).where(
            PlanRequest.merchant_id == merchant.id,
            PlanRequest.status == PlanRequestStatus.AWAITING_PAYMENT,
            PlanRequest.id != (keep.id if keep is not None else -1),
        )
    ).scalars():
        old.status, old.approved_by, old.approved_at = PlanRequestStatus.REJECTED, "superseded", at


def handle_plan_step(session: Session, event: InboundEvent, conversation: Conversation, merchant: Merchant) -> bool:
    """Plan choice and payment, for pending and active merchants. True if it handled the event."""
    phone = conversation.phone
    choice = choice_of(event)
    out = box(session)
    step = step_of(conversation, "plan:")
    auto = payments.automatic()

    if choice.startswith("plan:"):
        key = choice.removeprefix("plan:")
        live = billing.merchant_live_deposit(session, merchant.id) if auto else None
        if live is not None:  # pawaPay can't cancel a prompt: no second payment until it ends
            _show_waiting(session, conversation, live)
            return True
        if key == "change":
            show_plans(session, conversation, merchant)
            return True
        key = plans.RENAMED.get(key, key)  # a button sent before the plans changed
        if key not in plans.PAID_PLANS:
            return False
        if merchant.queued_request_id is not None:
            queued = session.get(PlanRequest, merchant.queued_request_id)
            out.buttons(
                phone,
                f"You've already renewed: your next *{plans.get_plan(queued.plan).name}* starts "
                + (
                    "when you use up your current drops."
                    if plans.never_ends(merchant.plan_ends)
                    else f"when the current plan ends on {when(merchant.plan_ends)}, or sooner if you use up your drops."
                ),
                [("m:menu", "Menu")],
            )
            return True
        request = plans.create_plan_request(session, merchant, key, at=event.received_at)
        if auto:
            _supersede_unpaid(session, merchant, request, event.received_at)
            _ask_to_pay(session, conversation, merchant, request)
        else:
            _show_manual(session, conversation, request)
        return True

    if choice.startswith(("chk:", "retry:")):
        deposit = _own_deposit(session, merchant, choice.split(":", 1)[1])
        if deposit is None:
            return False
        request = session.get(PlanRequest, deposit.plan_request_id)
        if not auto:
            _show_manual(session, conversation, request)
        elif choice.startswith("retry:"):
            if request.status in billing.PAYABLE:
                _pay(session, event, conversation, merchant, request, deposit.payer_phone)
            else:
                out.text(
                    phone, f"That payment request is already {request.status.lower()}. Send *menu* to see your options."
                )
        else:
            try:
                result = billing.check_deposit(session, deposit, event.received_at)
            except GatewayError:
                out.text(phone, "We couldn't check with Mobile Money just now. Try again in a minute.")
                return True
            if result in ("pending", "final") and deposit.status in billing.LIVE_DEPOSIT:
                _show_waiting(session, conversation, deposit)
            elif result == "final" and deposit.status == "FAILED":
                out.buttons(
                    phone, f"❌ {billing.failure_text(deposit.failure_code)}", billing.retry_buttons(request, deposit)
                )
            elif result == "final":
                show_menu(session, conversation, merchant, now=event.received_at)
        return True

    if choice.startswith(("pay:", "paynum:", "manual:")):
        action, raw_id = choice.split(":", 1)
        request = _own_request(session, merchant, raw_id)
        if request is None:
            return False
        if request.status not in billing.PAYABLE:
            out.text(
                phone, f"That payment request is already {request.status.lower()}. Send *menu* to see your options."
            )
            return True
        if action == "manual" or not auto:
            _show_manual(session, conversation, request)
        elif action == "pay":
            _pay(session, event, conversation, merchant, request, merchant.phone)
        else:
            live = billing.merchant_live_deposit(session, merchant.id)
            if live is not None:
                _show_waiting(session, conversation, live)
                return True
            go(conversation, "plan:paynum", request_id=request.id)
            out.text(phone, "Type the *MTN or Airtel number* to pay from (for example 0772 123456).")
        return True

    if step == "plan:paynum" and not is_reset(event):
        request = _own_request(session, merchant, str(ctx(conversation).get("request_id") or ""))
        if request is None or request.status not in billing.PAYABLE:
            show_plans(session, conversation, merchant)
            return True
        if not auto:
            _show_manual(session, conversation, request)
            return True
        try:
            payer = normalize_phone(text_of(event))
        except InvalidPhone:
            out.text(phone, "That doesn't look like a Ugandan mobile number. Try again, like 0772 123456.")
            return True
        _pay(session, event, conversation, merchant, request, payer)
        return True

    if choice.startswith("paid:"):
        request = _own_request(session, merchant, choice.removeprefix("paid:"))
        if request is None:
            return False
        if request.status not in billing.PAYABLE:
            out.text(phone, f"That payment request is already {request.status.lower()}.")
            return True
        plans.claim_payment(session, request, at=event.received_at)
        clear(conversation)
        plan = plans.get_plan(request.plan)
        out.text(phone, "🙏 Thank you! We're checking the payment and will message you as soon as your plan starts.")
        effects.notify_admins(
            session,
            f"💰 Payment claimed: {merchant.shop_name}, {plan.name}, {ugx(request.amount_ugx)}, "
            f"ref {request.momo_reference}, from {local_phone(merchant.phone)}.\n"
            f"{'A NEW shop: check its photos too. ' if merchant.status == MerchantStatus.PENDING else ''}"
            f"Check MoMo, then confirm on the dashboard: {get_settings().public_base_url}/admin/merchants/{merchant.id}\n"
            f"or here: /approve {request.momo_reference}\n"
            f"(add the FDN and code if you've already issued the EFRIS receipt: /approve {request.momo_reference} <FDN> <code>)\n"
            f"or: /reject {request.momo_reference}",
        )
        return True

    if step in ("plan:pay", "plan:paying", "plan:manual") and not is_reset(event):
        request = _own_request(session, merchant, str(ctx(conversation).get("request_id") or ""))
        if request is not None and request.status in billing.PAYABLE:
            live = billing.merchant_live_deposit(session, merchant.id) if auto else None
            if live is not None:
                _show_waiting(session, conversation, live)
            elif step == "plan:manual" or not auto:  # "plan:pay" was the manual step before 0002
                _show_manual(session, conversation, request)
            else:
                _ask_to_pay(session, conversation, merchant, request)
            return True
    if step == "plan:choose" and not is_reset(event):
        show_plans(session, conversation, merchant)
        return True
    return False


def _take_trial(session: Session, event: InboundEvent, conversation: Conversation, merchant: Merchant) -> None:
    """A new shop takes the free trial instead of paying. It waits for the same review."""
    if not plans.can_take_trial(merchant):
        show_plans(session, conversation, merchant)
        return
    claimed = session.execute(
        select(PlanRequest.id).where(
            PlanRequest.merchant_id == merchant.id, PlanRequest.status == PlanRequestStatus.PAYMENT_CLAIMED
        )
    ).first()
    live = billing.merchant_live_deposit(session, merchant.id) if payments.automatic() else None
    if claimed or live is not None:
        box(session).text(conversation.phone, "You've already paid for a plan, so there's no need for the free trial. "
                          "We'll message you as soon as we've checked it.")  # fmt: skip
        return
    merchant.trial_at = event.received_at
    _supersede_unpaid(session, merchant, None, event.received_at)
    clear(conversation)
    trial = plans.CATALOGUE[plans.TRIAL]
    box(session).text(
        conversation.phone,
        f"🎁 Great! We're checking {merchant.shop_name} now. Your {trial.drops} free deliveries start the moment "
        f"your shop is approved, and last {plans.TRIAL_DAYS} days. After that, a Weekly, Monthly or No-Expiry Bundle "
        f"plan comes with {plans.TRIAL_EXTRA_DROPS} extra drops if you buy it within {plans.TRIAL_EXTRA_DAYS} days. "
        "We'll message you here.",
    )
    effects.notify_admins(
        session,
        f"🎁 Free trial: {merchant.shop_name} ({merchant.sells}), {local_phone(merchant.phone)}. "
        f"Check its details and photos, then approve or turn it down: "
        f"{get_settings().public_base_url}/admin/merchants/{merchant.id}",
    )


def _id_step(session: Session, event: InboundEvent, conversation: Conversation, merchant: Merchant) -> bool:
    """The ID questions, for a shop that registered before they were asked. True if handled."""
    if not step_of(conversation, "id:") or is_reset(event):
        return False
    if shop_id.step(session, event, conversation, "id:"):
        shop_id.save(merchant, ctx(conversation), event.received_at)
        clear(conversation)
        effects.notify_admins(
            session,
            f"🪪 {merchant.shop_name} sent the ID of its {merchant.id_role}: "
            f"{get_settings().public_base_url}/admin/merchants/{merchant.id}",
        )
        if merchant.status == MerchantStatus.ACTIVE:
            show_menu(session, conversation, merchant, "✅ Thank you: your ID is saved.")
        else:
            box(session).text(conversation.phone, "✅ Thank you: your ID is saved.")
            handle_merchant_pending(session, event, conversation)
    return True


def _id_details(session: Session, conversation: Conversation, merchant: Merchant) -> None:
    if shop_id.missing(merchant):
        shop_id.start(session, conversation, "id:")
        return
    box(session).buttons(
        conversation.phone,
        f"🪪 We have the ID of *{merchant.id_name}* ({merchant.id_role}): {shop_id.ID_TYPES[merchant.id_type]} "
        f"ending {merchant.id_number[-4:]}, sent on {when(merchant.id_given_at)}.\n\n"
        "Has the person running the shop changed? Send their ID instead.",
        [("id:replace", "Send another ID"), ("m:menu", "Menu")],
    )


def handle_merchant_pending(session: Session, event: InboundEvent, conversation: Conversation) -> None:
    merchant = _merchant(session, conversation.phone)
    if shop_id.missing(merchant):  # registered before the ID was asked: first things first
        if not _id_step(session, event, conversation, merchant):
            shop_id.start(session, conversation, "id:")
        return
    if choice_of(event) == "trial:start":
        _take_trial(session, event, conversation, merchant)
        return
    if merchants.on_trial_review(merchant):
        clear(conversation)
        box(session).text(
            conversation.phone,
            f"🔎 We're checking {merchant.shop_name}. Your free trial starts the moment your shop is approved. "
            "We'll message you here.",
        )
        return
    if merchant.held_request_id is not None:
        clear(conversation)
        box(session).text(
            conversation.phone,
            f"🔎 Thanks! Your payment is in and we're checking {merchant.shop_name}. Your plan starts the moment "
            "your shop is approved. We'll message you here.",
        )
        return
    if handle_plan_step(session, event, conversation, merchant):
        return
    live = billing.merchant_live_deposit(session, merchant.id) if payments.automatic() else None
    if live is not None:
        _show_waiting(session, conversation, live)
        return
    claimed = (
        session.execute(
            select(PlanRequest)
            .where(PlanRequest.merchant_id == merchant.id, PlanRequest.status == PlanRequestStatus.PAYMENT_CLAIMED)
            .order_by(PlanRequest.id.desc())
        )
        .scalars()
        .first()
    )
    if claimed:
        box(session).buttons(
            conversation.phone,
            f"⏳ We're checking your payment for {plans.get_plan(claimed.plan).name} (ref {claimed.momo_reference}). "
            "We'll message you as soon as your plan starts.",
            [("plan:change", "Choose another plan")],
        )
        return
    show_plans(session, conversation, merchant)


# --- Active merchants ------------------------------------------------------------------


def show_menu(
    session: Session, conversation: Conversation, merchant: Merchant, intro: str = "", now: datetime | None = None
) -> Outgoing:
    clear(conversation)
    at = now or _now(conversation)
    has_drop = plans.has_drop(merchant, at)
    drops = f"{merchant.drops_left} drops left" if has_drop else "no drops available"
    if merchant.bonus_drops_left and merchant.bonus_drops_until and at < merchant.bonus_drops_until:
        drops += f" + {merchant.bonus_drops_left} 🎁"
    rows = [
        {"id": "m:book", "title": "Book a delivery", "description": "Send a parcel to a customer"},
        {"id": "m:orders", "title": "My orders", "description": "Where are my parcels?"},
        {"id": "m:cancel", "title": "Cancel an order", "description": "Before the rider picks it up"},
        {"id": "m:plan", "title": "My plan", "description": drops},
        {"id": "m:buy", "title": "Buy or renew plan", "description": "Top up your drops"},
        {"id": "m:tin", "title": "Tax details (TIN)", "description": merchant.tin or "Optional: for VAT invoices"},
        {"id": "m:id", "title": "ID details", "description": "⚠️ Needed: tap to add" if shop_id.missing(merchant)
         else short(f"{merchant.id_name} ({merchant.id_role})", 72)},
        {"id": "m:help", "title": "Help", "description": "How Menions works"},
    ]
    body = (intro + "\n\n" if intro else "") + f"*{merchant.shop_name}*: what would you like to do?"
    if shop_id.missing(merchant):
        body += "\n\n⚠️ We need the ID of the shop's owner or the person who represents them: tap *ID details*."
    return box(session).list(conversation.phone, body, "Menu", [{"title": "Menions", "rows": rows}])


def _now(conversation: Conversation) -> datetime:
    return conversation.last_inbound_at


def _start_booking(session: Session, conversation: Conversation, merchant: Merchant) -> None:
    refusal = plans.drop_refusal(merchant, _now(conversation))
    if merchant.status != MerchantStatus.ACTIVE or not merchant.active:
        refusal = "merchant_not_active"
    if refusal:
        buttons = [("m:buy", "Buy a plan")] if refusal != "merchant_not_active" else [("m:menu", "Menu")]
        text = REFUSALS[refusal] + " Buy a plan to keep booking."
        if merchant.bonus_drops_left and merchant.bonus_drops_until and _now(conversation) < merchant.bonus_drops_until:
            nxt = plans.next_bonus_day(merchant, _now(conversation))
            if nxt is not None:
                text += f"\n\n🎁 You still have {merchant.bonus_drops_left} free thank-you drops: use them on {nxt:%A %d %b}."
        box(session).buttons(conversation.phone, text, buttons)
        return
    go(conversation, "book:name")
    how = (
        "📦 *New delivery.* Who is it for?\n\n"
        "• Share their contact: 📎 → *Contact*\n"
        "• Or type the *customer's name*\n\n"
        f"_We deliver within {service_area.AREA_NAME}._"
    )
    recent = _recent_customers(session, merchant)
    if recent:
        rows = [
            {"id": f"cust:{o.id}", "title": short(o.customer_name, 24), "description": local_phone(o.customer_phone)}
            for o in recent
        ]
        box(session).list(
            conversation.phone, how + "\n• Or pick a recent customer below", "Recent customers",
            [{"title": "Recent customers", "rows": rows}],
        )  # fmt: skip
    else:
        box(session).text(conversation.phone, how + "\n\n(Send *menu* any time to stop.)")


def _recent_customers(session: Session, merchant: Merchant, limit: int = 9) -> list[Order]:
    """The newest order for each of the shop's latest distinct customers."""
    seen: dict[str, Order] = {}
    for order in session.execute(
        select(Order).where(Order.merchant_id == merchant.id).order_by(Order.id.desc()).limit(100)
    ).scalars():
        if order.customer_phone not in seen:
            seen[order.customer_phone] = order
            if len(seen) == limit:
                break
    return list(seen.values())


def _from_contact(event: InboundEvent) -> tuple[str, str | None] | None:
    """(name, phone) from a shared contact card; phone is None if no number is a Ugandan mobile."""
    if not isinstance(event, ContactShared) or not event.contacts:
        return None
    name, numbers = event.contacts[0]
    for number in numbers:
        try:
            return name, normalize_phone(number)
        except InvalidPhone:
            continue
    return name, None


def _ask_package(session: Session, conversation: Conversation, name: str, customer_phone: str) -> None:
    go(conversation, "book:package", name=name, phone=customer_phone, agreed_at=None)
    box(session).text(
        conversation.phone,
        f"👤 {name}, {local_phone(customer_phone)}\n\nWhat are you sending? (for example: _2 dresses in a black bag_)",
    )


def _agreed_before(session: Session, merchant: Merchant, customer_phone: str) -> datetime | None:
    """When this shop told us this customer agreed to our messages, so we ask only once."""
    return session.execute(
        select(func.min(Order.customer_agreed_at)).where(
            Order.merchant_id == merchant.id, Order.customer_phone == customer_phone
        )
    ).scalar()


def _ask_agreed(session: Session, conversation: Conversation) -> None:
    box(session).buttons(
        conversation.phone,
        f"Has {ctx(conversation)['name']} agreed to get WhatsApp messages from Menions about their deliveries?\n\n"
        "Please say yes only if they told you so. If not, you can still book: we'll give you a link to send them.",
        [("agreed:yes", "Yes, they agreed"), ("agreed:no", "Not yet"), ("m:menu", "Cancel")],
    )


def _show_summary(session: Session, conversation: Conversation, merchant: Merchant) -> None:
    box(session).buttons(conversation.phone, _booking_summary(ctx(conversation), merchant, _now(conversation)),
                         [("book:yes", "Confirm"), ("book:redo", "Start again"), ("m:menu", "Cancel")])  # fmt: skip


def _booking_summary(c: dict, merchant: Merchant, at: datetime | None = None) -> str:
    if at is not None and plans.bonus_available(merchant, at):
        uses = f"This uses 1 of your {merchant.bonus_drops_left} free thank-you drops 🎁"
    else:
        uses = f"This uses 1 of your {merchant.drops_left} drops."
    return (
        "Please check this booking:\n"
        f"Customer: {c['name']}, {local_phone(c['phone'])}\n"
        f"Package: {c['package']}\n"
        f"Notes: {c.get('notes') or 'none'}\n"
        f"Agreed to our messages: {'yes' if c.get('agreed_at') else 'not yet'}\n\n"
        f"{uses}"
    )


def _booking_step(
    session: Session, event: InboundEvent, conversation: Conversation, merchant: Merchant, step: str
) -> None:
    phone, text, choice = conversation.phone, text_of(event), choice_of(event)
    out = box(session)

    if step == "book:name":
        contact = _from_contact(event)
        if choice.startswith("cust:"):
            past = session.get(Order, int(choice[5:])) if choice[5:].isdigit() else None
            if past is not None and past.merchant_id == merchant.id:
                _ask_package(session, conversation, past.customer_name, past.customer_phone)
                return
        if contact:
            name, customer_phone = contact
            name = name or "Customer"
            if customer_phone:
                _ask_package(session, conversation, name, customer_phone)
            else:
                go(conversation, "book:phone", name=name)
                out.text(
                    phone,
                    f"That contact has no Ugandan mobile number. Type {name}'s *phone number* (e.g. 0772 123456).",
                )
            return
        if not 2 <= len(text) <= 80:
            out.text(phone, "Please type the customer's name, or share their contact (📎 → Contact).")
            return
        go(conversation, "book:phone", name=text)
        out.text(phone, f"{text}'s *phone number*? (for example 0772 123456), or share their contact.")
    elif step == "book:phone":
        contact = _from_contact(event)
        try:
            if contact and contact[1]:
                customer_phone = contact[1]
            else:
                customer_phone = normalize_phone(text)
        except InvalidPhone:
            out.text(phone, "That doesn't look like a Ugandan mobile number. Try again, like 0772 123456.")
            return
        _ask_package(session, conversation, ctx(conversation).get("name") or "Customer", customer_phone)
    elif step == "book:package":
        if not 2 <= len(text) <= 200:
            out.text(phone, "Please describe the package briefly.")
            return
        go(conversation, "book:notes", package=text)
        out.buttons(
            phone, "Any *notes for the rider*? (e.g. fragile, call before coming)", [("notes:none", "No notes")]
        )
    elif step == "book:notes":
        notes = None if choice == "notes:none" else text[:300]
        if choice != "notes:none" and not text:
            out.buttons(phone, "Type a note, or tap *No notes*.", [("notes:none", "No notes")])
            return
        before = _agreed_before(session, merchant, ctx(conversation)["phone"])
        if before is None:
            go(conversation, "book:agreed", notes=notes)
            _ask_agreed(session, conversation)
            return
        go(conversation, "book:confirm", notes=notes, agreed_at=before.isoformat())
        _show_summary(session, conversation, merchant)
    elif step == "book:agreed":
        if choice not in ("agreed:yes", "agreed:no"):
            _ask_agreed(session, conversation)
            return
        agreed_at = event.received_at.isoformat() if choice == "agreed:yes" else None
        go(conversation, "book:confirm", agreed_at=agreed_at)
        _show_summary(session, conversation, merchant)
    elif step == "book:confirm":
        if choice == "book:redo":
            _start_booking(session, conversation, merchant)
            return
        if choice != "book:yes":
            out.buttons(
                phone,
                "Tap *Confirm* to book.",
                [("book:yes", "Confirm"), ("book:redo", "Start again"), ("m:menu", "Cancel")],
            )
            return
        c = ctx(conversation)
        try:
            order, side_effects = orders.create_order(
                session, merchant, customer_name=c["name"], customer_phone=c["phone"], package=c["package"],
                notes=c.get("notes"), at=event.received_at,
                customer_agreed_at=datetime.fromisoformat(c["agreed_at"]) if c.get("agreed_at") else None,
            )  # fmt: skip
        except TransitionConditionFailed as exc:
            clear(conversation)
            out.buttons(
                phone,
                REFUSALS.get(exc.reason, "Sorry, we couldn't book that."),
                [("m:buy", "Buy a plan"), ("m:menu", "Menu")],
            )
            return
        clear(conversation)
        out.text(
            phone,
            f"✅ Booked *{order.code}* for {order.customer_name}. {merchant.drops_left} drops left.\n\n"
            + effects.code_heads_up(order),
        )
        out.text(phone, effects.code_for_customer(order, merchant))  # its own message, to forward as it is
        out.buttons(phone, effects.booking_link_message(order), [(f"pin:{order.id}", "Share their location")])
        effects.run(session, side_effects, actor_phone=phone)


def _list_orders(session: Session, conversation: Conversation, merchant: Merchant) -> None:
    rows = (
        session.execute(select(Order).where(Order.merchant_id == merchant.id).order_by(Order.id.desc()).limit(10))
        .scalars()
        .all()
    )
    if not rows:
        show_menu(session, conversation, merchant, "You haven't booked any deliveries yet.")
        return
    lines = [
        f"*{o.code}* · {o.customer_name} · {STATUS_LABELS[S(o.status)]}"
        + (f" · code {o.drop_code}" if o.status in OPEN_FOR_CODE else "")
        for o in rows
    ]
    waiting = [o for o in rows if o.status == S.BOOKED]
    text = "Your latest orders:\n" + "\n".join(lines)
    buttons = [("m:book", "Book a delivery"), ("m:menu", "Menu")]
    if waiting:
        link = chat_link(waiting[0].code)
        if link:
            text += f"\n\nCustomer for {waiting[0].code} hasn't shared a location yet. Their link:\n{link}"
        text += "\nOr share it for them: tap *Share their location*."
        buttons.insert(0, (f"pin:{waiting[0].id}", "Share their location"))
    box(session).buttons(conversation.phone, short(text, 1000), buttons)


def _cancel_list(session: Session, conversation: Conversation, merchant: Merchant) -> None:
    rows = session.execute(
        select(Order).where(Order.merchant_id == merchant.id, Order.status.in_(CANCELLABLE), Order.collect_from.is_(None))
        .order_by(Order.id.desc()).limit(10)
    ).scalars().all()  # fmt: skip
    if not rows:
        show_menu(session, conversation, merchant, "There's nothing you can cancel right now.")
        return
    items = [
        {"id": f"cx:{o.id}", "title": o.code, "description": short(f"{o.customer_name} · {o.package}", 72)}
        for o in rows
    ]
    box(session).list(
        conversation.phone, "Which order do you want to cancel?", "Choose order", [{"title": "Orders", "rows": items}]
    )


def _cancel(session: Session, event: InboundEvent, conversation: Conversation, merchant: Merchant, choice: str) -> None:
    phone, out = conversation.phone, box(session)
    order_id = choice.split(":", 1)[1]
    order = session.get(Order, int(order_id)) if order_id.isdigit() else None
    if order is None or order.merchant_id != merchant.id:
        show_menu(session, conversation, merchant)
        return
    if choice.startswith("cx:"):
        out.buttons(phone, f"Cancel *{order.code}* for {order.customer_name}?",
                    [(f"cxy:{order.id}", "Yes, cancel it"), ("m:menu", "Keep it")])  # fmt: skip
        return
    before = merchant.drops_left or 0
    try:
        side_effects = orders.transition(session, order, S.CANCELLED, "merchant", merchant.id, at=event.received_at)
    except (InvalidTransition, TransitionConditionFailed):
        label = STATUS_LABELS[S(order.status)].lower()
        show_menu(session, conversation, merchant, f"{order.code} can't be cancelled any more ({label}).")
        return
    # transition() re-reads the merchant row into this same object, so drops_left is current.
    if (merchant.drops_left or 0) > before:
        note = f"❌ {order.code} cancelled. The drop is back on your plan: {merchant.drops_left} left."
    else:
        note = f"❌ {order.code} cancelled."
    show_menu(session, conversation, merchant, note)
    effects.run(session, side_effects, actor_phone=phone)


def _plan_status(session: Session, conversation: Conversation, merchant: Merchant) -> None:
    now = _now(conversation)
    if merchant.plan is None:
        text = "You don't have a plan yet."
    else:
        plan = plans.get_plan(merchant.plan)
        if merchant.plan_ends and merchant.plan_ends > now:
            text = (
                f"*{plan.name}*: {merchant.drops_left} of {plan.drops} drops left, {plans.until(merchant.plan_ends)}."
            )
        else:
            text = f"Your *{plan.name}* plan ended on {when(merchant.plan_ends)}."
        if merchant.bonus_drops_left and merchant.bonus_drops_until and now < merchant.bonus_drops_until:
            days = " / ".join(f"{d:%a %d %b}" for d in plans.bonus_dates(merchant.plan_starts))
            text += (
                f"\n🎁 {merchant.bonus_drops_left} free thank-you drops for {days}: "
                f"{plans.bonus_usable_now(merchant, now)} usable now."
            )
        if merchant.queued_request_id is not None:
            queued = session.get(PlanRequest, merchant.queued_request_id)
            text += f"\n🔄 Renewed: your next {plans.get_plan(queued.plan).name} is paid and starts after this one."
    box(session).buttons(conversation.phone, text, [("m:buy", "Buy or renew plan"), ("m:menu", "Menu")])


_TIN = re.compile(r"^\d{10}$")


def _tin(session: Session, event: InboundEvent, conversation: Conversation, merchant: Merchant, choice: str) -> None:
    """Optional: a VAT-registered shop's TIN goes on its EFRIS invoices. Never required."""
    phone, out = conversation.phone, box(session)
    if choice == "tin:remove":
        merchant.tin = None
        show_menu(session, conversation, merchant, "Your TIN was removed. Receipts will show no TIN.")
        return
    if choice == "m:tin":
        go(conversation, "tin:ask")
        now = f"Your TIN on file: *{merchant.tin}*.\n\n" if merchant.tin else ""
        buttons = [("tin:remove", "Remove TIN"), ("m:menu", "Menu")] if merchant.tin else [("m:menu", "Menu")]
        out.buttons(
            phone,
            f"{now}If your shop is registered for VAT, type your *10-digit TIN* and we'll put it on your tax receipts "
            "so you can claim the VAT. Not registered? You don't need one.",
            buttons,
        )
        return
    raw = re.sub(r"\s", "", text_of(event))
    if not _TIN.match(raw):
        out.buttons(phone, "A TIN is 10 digits, like 1000123456. Type it again, or go back to the menu.",
                    [("m:menu", "Menu")])  # fmt: skip
        return
    merchant.tin = raw
    show_menu(session, conversation, merchant, f"✅ TIN {raw} saved. It will be on your next tax receipts.")


HELP = (
    "*How Menions works*\n"
    "1. Book a delivery here (Menu → Book a delivery).\n"
    "2. Forward your customer the *delivery code* message we send you, and the link: with it they share "
    "their location with us.\n"
    "3. A rider picks up from your shop and delivers. Your customer tells the rider the 4-digit code once "
    "they have the parcel: no code, no handover. (*My orders* shows the code again.)\n"
    "4. You get a receipt for every step.\n\n"
    "We only deliver: payment for the goods is between you and your customer.\n\n"
    f"Where: {service_area.AREA_NAME}. A customer further out is told, and you get the drop back.\n\n"
    "Each delivery uses one drop from your plan. Cancelled before pickup? The drop comes back."
)


def code_for_shop(order: Order, opening: str) -> str:
    return (
        f"{opening} for *{order.code}*. We're finding a rider.\n\n"
        f"🔑 {order.customer_name}'s delivery code is *{order.drop_code}*. Make sure they have it: forward them the "
        "code message we sent when you booked. They tell the rider the code only once they have the parcel."
    )


def _share_drop_pin(session, event, conversation, merchant, choice) -> None:
    """The shop shares where the customer is (they asked them by phone), instead of the customer.
    Same area rules as a customer's pin; the shop gets the delivery code to pass on."""
    from app.bots import customer as customer_bot  # it imports nothing from here

    phone, out = conversation.phone, box(session)
    order_id = int(choice.split(":", 1)[1]) if choice.startswith("pin:") and choice[4:].isdigit() else None
    order_id = order_id or ctx(conversation).get("drop_order_id")
    order = session.get(Order, order_id) if order_id else None
    if order is None or order.merchant_id != merchant.id:
        clear(conversation)
        show_menu(session, conversation, merchant, "We couldn't find that order.")
        return
    if order.status != S.BOOKED:
        clear(conversation)
        show_menu(
            session,
            conversation,
            merchant,
            f"{order.code} already has its location ({STATUS_LABELS[S(order.status)]}).",
        )
        return
    if not isinstance(event, LocationShared):
        go(conversation, "drop:pin", drop_order_id=order.id)
        out.location_request(
            phone,
            f"📍 Where is {order.customer_name}? Ask them, then send that place: 📎 → *Location*, and search for it or "
            f"move the pin. (Send *menu* to stop.)",
        )
        return

    area = service_area.check(event.lat, event.lng)
    if area.where == service_area.Where.OUTSIDE:
        out.location_request(
            phone,
            f"Sorry, that place is {area.distance_text} outside the area we serve, {service_area.AREA_NAME}. "
            f"Send another location for {order.code}, or send *menu* to stop.",
        )
        return
    order.drop_lat, order.drop_lng = event.lat, event.lng
    named = ", ".join(p for p in (event.name, event.address) if p)
    if named:
        order.drop_text = named[:200]
    clear(conversation)
    if area.where == service_area.Where.EDGE:
        first = order.area_check != AreaCheck.REVIEW
        order.area_check = AreaCheck.REVIEW
        order.updated_at = event.received_at
        if first:
            customer_bot.flag_for_review(session, order, merchant, area, event.received_at)
        out.text(phone, f"📍 That place is just outside the area we usually serve, so our office is checking {order.code}. "
                        "We'll message you as soon as they decide.")  # fmt: skip
        return
    order.area_check = None
    try:
        side_effects = orders.transition(session, order, S.READY, Actor.MERCHANT, actor_id=merchant.phone,
                                         at=event.received_at, data={"pin_by": "shop"})  # fmt: skip
    except (InvalidTransition, TransitionConditionFailed):
        show_menu(session, conversation, merchant, f"We couldn't update {order.code}.")
        return
    out.text(phone, code_for_shop(order, "📍 Location saved"))
    effects.run(session, side_effects, actor_phone=phone)


def handle_merchant(session: Session, event: InboundEvent, conversation: Conversation) -> None:
    merchant = _merchant(session, conversation.phone)
    choice = choice_of(event)
    started = plans.roll_over(session, merchant, event.received_at)
    if started is not None:
        box(session).text(conversation.phone, "🔄 " + plans.start_message(started))

    if is_reset(event) or choice == "m:menu":
        show_menu(session, conversation, merchant)
        return
    if choice == "m:book":
        _start_booking(session, conversation, merchant)
        return
    if choice == "m:orders":
        _list_orders(session, conversation, merchant)
        return
    if choice == "m:cancel":
        _cancel_list(session, conversation, merchant)
        return
    if choice.startswith(("cx:", "cxy:")):
        _cancel(session, event, conversation, merchant, choice)
        return
    if choice == "m:plan":
        _plan_status(session, conversation, merchant)
        return
    if choice == "m:buy":
        show_plans(session, conversation, merchant)
        return
    if choice in ("m:tin", "tin:remove"):
        _tin(session, event, conversation, merchant, choice)
        return
    if step_of(conversation, "tin:") and not is_reset(event):
        _tin(session, event, conversation, merchant, choice)
        return
    if choice in ("m:id", "id:replace"):
        if choice == "id:replace":
            shop_id.start(session, conversation, "id:")
        else:
            _id_details(session, conversation, merchant)
        return
    if _id_step(session, event, conversation, merchant):
        return
    if choice == "m:help":
        box(session).buttons(conversation.phone, HELP, [("m:book", "Book a delivery"), ("m:menu", "Menu")])
        return
    if handle_plan_step(session, event, conversation, merchant):
        return

    if choice.startswith("pin:") or (step_of(conversation, "drop:") and isinstance(event, LocationShared)):
        _share_drop_pin(session, event, conversation, merchant, choice)
        return

    step = step_of(conversation, "book:")
    if step:
        _booking_step(session, event, conversation, merchant, step)
        return
    show_menu(session, conversation, merchant)
