"""Reviewing a new shop. A shop signs up on WhatsApp (details, pickup pin, photos of what it
sells) and pays for a plan. The plan is held (merchant.held_request_id) until an admin looks at
the shop: approving starts the plan from that moment; turning it down refunds the payment.

A new shop can take the free trial instead of paying (merchant.trial_at, plans.TRIAL): it waits
for the same review, approving starts the 5 free drops, and turning it down refunds nothing.

A shop that registered but hasn't chosen a plan or the trial yet (not_chosen) is shown to the
office too: it can start the free trial for the shop (approve_on_trial) or turn it down."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session

from app import billing, plans
from app.bots.common import box, local_phone
from app.bots.effects import notify_admins
from app.models import Conversation, Merchant, MerchantStatus, PlanRequest, PlanRequestStatus, Refund
from app.whatsapp import templates

MAX_SAMPLE_PHOTOS = 3


class ReviewError(Exception):
    pass


def waiting_for_review():
    """The WHERE clause for shops waiting for an admin: they paid, or took the free trial."""
    return (Merchant.status == MerchantStatus.PENDING) & or_(
        Merchant.held_request_id.is_not(None), Merchant.trial_at.is_not(None)
    )


def awaiting_review(session: Session) -> list[Merchant]:
    """Shops that paid (or took the free trial) and are waiting for an admin, oldest first."""
    return list(session.execute(select(Merchant).where(waiting_for_review()).order_by(Merchant.id)).scalars())


def not_chosen():
    """The WHERE clause for registered shops that haven't chosen a plan or the free trial yet, and
    have no payment claimed (a claimed payment is in the payments queue instead)."""
    claimed = exists().where(
        PlanRequest.merchant_id == Merchant.id, PlanRequest.status == PlanRequestStatus.PAYMENT_CLAIMED
    )
    return (
        (Merchant.status == MerchantStatus.PENDING)
        & Merchant.held_request_id.is_(None)
        & Merchant.trial_at.is_(None)
        & ~claimed
    )


def registered_not_chosen(session: Session) -> list[Merchant]:
    """Registered shops that stopped before choosing a plan or the free trial, newest first."""
    return list(session.execute(select(Merchant).where(not_chosen()).order_by(Merchant.id.desc())).scalars())


def is_not_chosen(merchant: Merchant) -> bool:
    return (
        merchant.status == MerchantStatus.PENDING and merchant.held_request_id is None and merchant.trial_at is None
    )


def payment_under_way(session: Session, merchant: Merchant) -> bool:
    """A payment the shop says it sent by hand, or a PIN prompt still running."""
    claimed = session.execute(
        select(PlanRequest.id).where(
            PlanRequest.merchant_id == merchant.id, PlanRequest.status == PlanRequestStatus.PAYMENT_CLAIMED
        )
    ).first()
    return claimed is not None or billing.merchant_live_deposit(session, merchant.id) is not None


def on_trial_review(merchant: Merchant) -> bool:
    """Waiting for review on the free trial, with nothing paid."""
    return (
        merchant.status == MerchantStatus.PENDING and merchant.trial_at is not None and merchant.held_request_id is None
    )


def _lock(session: Session, merchant: Merchant) -> Merchant:
    return session.execute(
        select(Merchant).where(Merchant.id == merchant.id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one()


def _held(session: Session, merchant: Merchant) -> PlanRequest | None:
    """The plan the shop paid for, or None for a shop on the free trial."""
    if on_trial_review(merchant):
        return None
    if merchant.status != MerchantStatus.PENDING or merchant.held_request_id is None:
        raise ReviewError(f"{merchant.shop_name} is not waiting for review (status {merchant.status.lower()})")
    return session.get(PlanRequest, merchant.held_request_id)


def approve(session: Session, merchant: Merchant, admin: str, at: datetime) -> plans.PlanStart:
    """The shop passed review: it becomes ACTIVE and the plan it paid for (or its free trial)
    starts now."""
    merchant = _lock(session, merchant)
    request = _held(session, merchant)
    merchant.status = MerchantStatus.ACTIVE
    merchant.held_request_id = None
    merchant.reviewed_at, merchant.reviewed_by, merchant.review_note = at, admin, None
    start = plans.start_trial(merchant, at) if request is None else plans.start_or_queue(merchant, request, at)
    session.flush()

    from app.bots import merchant as merchant_bot

    conversation = session.get(Conversation, merchant.phone)
    if conversation is None:
        conversation = Conversation(phone=merchant.phone, role="merchant", context={})
        session.add(conversation)
    menu = merchant_bot.show_menu(
        session, conversation, merchant,
        f"🎉 {merchant.shop_name} is approved. Welcome to Menions! {plans.start_message(start)}", now=at,
    )  # fmt: skip
    if request is not None:  # the template says "the plan you paid for": not for the free trial
        menu.use_template(templates.SHOP_APPROVED, merchant.shop_name, start.plan.name)
    notify_admins(session, f"✅ {merchant.shop_name} approved by {admin}: now on {start.plan.name}.")
    return start


def approve_on_trial(session: Session, merchant: Merchant, admin: str, at: datetime) -> plans.PlanStart:
    """The office starts the free trial for a shop that registered but hasn't chosen a plan or
    the trial: the same as the shop tapping Try free, then being approved."""
    merchant = _lock(session, merchant)
    if not is_not_chosen(merchant) or not plans.can_take_trial(merchant):
        raise ReviewError(f"{merchant.shop_name} can't be started on the free trial now")
    if payment_under_way(session, merchant):
        raise ReviewError(f"{merchant.shop_name} has a payment under way: deal with the payment instead")
    from app.bots import merchant as merchant_bot

    merchant.trial_at = at
    merchant_bot._supersede_unpaid(session, merchant, None, at)
    session.flush()
    return approve(session, merchant, admin, at)


def reject(session: Session, merchant: Merchant, admin: str, reason: str, at: datetime) -> Refund | None:
    """The shop is turned down: it is told why and its payment is sent back. A payment made
    by hand (not through pawaPay) must already have been sent back by hand: this records it.
    A shop on the free trial paid nothing: no refund (returns None)."""
    reason = " ".join((reason or "").split())
    if not reason:
        raise ReviewError("give a reason: the shop is told it")
    merchant = _lock(session, merchant)
    if is_not_chosen(merchant):  # registered, nothing chosen: nothing paid, unless a payment is under way
        if payment_under_way(session, merchant):
            raise ReviewError(f"{merchant.shop_name} has a payment under way: deal with the payment first")
        from app.bots import merchant as merchant_bot

        merchant_bot._supersede_unpaid(session, merchant, None, at)  # a plan chosen and never paid
        request = None
    else:
        request = _held(session, merchant)
    merchant.status = MerchantStatus.REJECTED
    merchant.held_request_id = None
    merchant.reviewed_at, merchant.reviewed_by, merchant.review_note = at, admin, reason[:300]
    session.flush()
    who = f"{merchant.shop_name} ({local_phone(merchant.phone)})"
    sorry = f"Sorry, we can't take on {merchant.shop_name} right now: {merchant.review_note}"
    if request is None:
        box(session).text(merchant.phone, sorry)
        notify_admins(session, f"⛔ {who} (nothing paid) turned down by {admin}: {merchant.review_note}")
        return None
    box(session).text(merchant.phone, sorry + "\n\nYour payment is being sent back to you.")
    try:
        refund = billing.request_refund(session, request, f"shop not approved: {reason}", admin, at)
    except billing.BillingError as exc:
        raise ReviewError(str(exc)) from None
    notify_admins(session, f"⛔ {who} turned down by {admin}: {merchant.review_note}")
    return refund


def paid_by_hand(session: Session, merchant: Merchant) -> bool:
    """Whether the held payment came by hand, so turning the shop down needs a manual refund first."""
    if merchant.held_request_id is None:
        return False
    request = session.get(PlanRequest, merchant.held_request_id)
    return billing.approving_deposit(session, request) is None
