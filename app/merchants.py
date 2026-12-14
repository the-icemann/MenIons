"""Reviewing a new shop. A shop signs up on WhatsApp (details, pickup pin, photos of what it
sells) and pays for a plan. The plan is held (merchant.held_request_id) until an admin looks at
the shop: approving starts the plan from that moment; turning it down refunds the payment."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import billing, plans
from app.bots.common import box, local_phone
from app.bots.effects import notify_admins
from app.models import Conversation, Merchant, MerchantStatus, PlanRequest, Refund
from app.whatsapp import templates

MAX_SAMPLE_PHOTOS = 3


class ReviewError(Exception):
    pass


def awaiting_review(session: Session) -> list[Merchant]:
    """Shops that paid and are waiting for an admin, oldest first."""
    return list(
        session.execute(
            select(Merchant)
            .where(Merchant.status == MerchantStatus.PENDING, Merchant.held_request_id.is_not(None))
            .order_by(Merchant.id)
        ).scalars()
    )


def _lock(session: Session, merchant: Merchant) -> Merchant:
    return session.execute(
        select(Merchant).where(Merchant.id == merchant.id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one()


def _held(session: Session, merchant: Merchant) -> PlanRequest:
    if merchant.status != MerchantStatus.PENDING or merchant.held_request_id is None:
        raise ReviewError(f"{merchant.shop_name} is not waiting for review (status {merchant.status.lower()})")
    return session.get(PlanRequest, merchant.held_request_id)


def approve(session: Session, merchant: Merchant, admin: str, at: datetime) -> plans.PlanStart:
    """The shop passed review: it becomes ACTIVE and the plan it paid for starts now."""
    merchant = _lock(session, merchant)
    request = _held(session, merchant)
    merchant.status = MerchantStatus.ACTIVE
    merchant.held_request_id = None
    merchant.reviewed_at, merchant.reviewed_by, merchant.review_note = at, admin, None
    start = plans.start_or_queue(merchant, request, at)
    session.flush()

    from app.bots import merchant as merchant_bot

    conversation = session.get(Conversation, merchant.phone)
    if conversation is None:
        conversation = Conversation(phone=merchant.phone, role="merchant", context={})
        session.add(conversation)
    merchant_bot.show_menu(
        session, conversation, merchant,
        f"🎉 {merchant.shop_name} is approved. Welcome to Menions! {plans.start_message(start)}", now=at,
    ).use_template(templates.SHOP_APPROVED, merchant.shop_name, start.plan.name)  # fmt: skip
    notify_admins(session, f"✅ {merchant.shop_name} approved by {admin}: now on {start.plan.name}.")
    return start


def reject(session: Session, merchant: Merchant, admin: str, reason: str, at: datetime) -> Refund:
    """The shop is turned down: it is told why and its payment is sent back. A payment made
    by hand (not through pawaPay) must already have been sent back by hand: this records it."""
    reason = " ".join((reason or "").split())
    if not reason:
        raise ReviewError("give a reason: the shop is told it")
    merchant = _lock(session, merchant)
    request = _held(session, merchant)
    merchant.status = MerchantStatus.REJECTED
    merchant.held_request_id = None
    merchant.reviewed_at, merchant.reviewed_by, merchant.review_note = at, admin, reason[:300]
    session.flush()
    box(session).text(
        merchant.phone,
        f"Sorry, we can't take on {merchant.shop_name} right now: {merchant.review_note}\n\n"
        "Your payment is being sent back to you.",
    )
    try:
        refund = billing.request_refund(session, request, f"shop not approved: {reason}", admin, at)
    except billing.BillingError as exc:
        raise ReviewError(str(exc)) from None
    who = f"{merchant.shop_name} ({local_phone(merchant.phone)})"
    notify_admins(session, f"⛔ {who} turned down by {admin}: {merchant.review_note}")
    return refund


def paid_by_hand(session: Session, merchant: Merchant) -> bool:
    """Whether the held payment came by hand, so turning the shop down needs a manual refund first."""
    if merchant.held_request_id is None:
        return False
    request = session.get(PlanRequest, merchant.held_request_id)
    return billing.approving_deposit(session, request) is None
