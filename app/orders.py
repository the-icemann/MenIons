"""The order state machine.

create_order() and transition() are the only ways to set orders.status. Each validates the
move, checks its condition, writes one order_events row, issues the receipts that go with
it, and returns the side effects (messages to send) for the caller to perform. Neither
sends anything itself, and neither commits: the caller owns the transaction.
"""

from __future__ import annotations

import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import plans, receipts
from app.clock import utcnow
from app.config import get_settings
from app.models import (
    Actor,
    AdminAlert,
    CheckIn,
    EventKind,
    FailureReview,
    Media,
    Merchant,
    MerchantStatus,
    Order,
    OrderEvent,
    OrderStatus,
    ParcelReturn,
    Rider,
    order_code_seq,
)
from app.phones import normalize_phone

S = OrderStatus
A = Actor

# (from, to) -> who may trigger it. Anything not listed here is not allowed.
TRANSITIONS: dict[tuple[str, str], frozenset[str]] = {
    # The customer shares a location inside the service area; or one just outside it, and an owner
    # or admin allows it (app/service_area.py).
    (S.BOOKED, S.READY): frozenset({A.CUSTOMER, A.MERCHANT, A.ADMIN}),  # the shop may share the customer's pin
    (S.READY, S.ASSIGNED): frozenset({A.RIDER, A.ADMIN}),
    (S.ASSIGNED, S.PICKED_UP): frozenset({A.RIDER}),
    (S.PICKED_UP, S.DELIVERED): frozenset({A.RIDER}),
    # The rider, once checked in at the customer's (arrived_at); the office, when the rider can't
    # (no GPS, a dead phone): /notdelivered.
    (S.PICKED_UP, S.FAILED): frozenset({A.RIDER, A.ADMIN}),
    (S.FAILED, S.READY): frozenset({A.ADMIN}),
    # A rider gives a job back before collecting it; the office can take it back, or give it to
    # another rider, at any stage.
    (S.ASSIGNED, S.READY): frozenset({A.RIDER, A.ADMIN}),
    (S.PICKED_UP, S.READY): frozenset({A.ADMIN}),
    (S.ASSIGNED, S.ASSIGNED): frozenset({A.ADMIN}),
    (S.PICKED_UP, S.ASSIGNED): frozenset({A.ADMIN}),
    (S.FAILED, S.ASSIGNED): frozenset({A.ADMIN}),
    # SYSTEM: the customer's location is too far outside the service area.
    (S.BOOKED, S.CANCELLED): frozenset({A.MERCHANT, A.ADMIN, A.SYSTEM}),
    (S.READY, S.CANCELLED): frozenset({A.MERCHANT, A.ADMIN}),
    (S.ASSIGNED, S.CANCELLED): frozenset({A.MERCHANT, A.ADMIN}),
    (S.PICKED_UP, S.CANCELLED): frozenset({A.ADMIN}),
    (S.FAILED, S.CANCELLED): frozenset({A.ADMIN}),
}

HAND_BACK_REASONS = frozenset({"bike", "shop_not_ready", "too_far", "other"})
AT_OFFICE = "office"
FAIL_REASONS = frozenset({"unreachable", "refused", "wrong_address", "other"})
MAX_DROP_CODE_ATTEMPTS = 3


class InvalidTransition(Exception):
    """The move is not in the transition table, or this actor may not make it."""


class TransitionConditionFailed(Exception):
    """The move is allowed but its condition is not met. `reason` is a stable code."""

    def __init__(self, reason: str, message: str | None = None):
        super().__init__(message or reason)
        self.reason = reason


class DropCodeRejected(TransitionConditionFailed):
    """A wrong drop code, or the order is locked after too many.

    The attempt has been written to order_events (and, on the last one, an admin alert).
    The caller MUST COMMIT after catching this, not roll back, or the attempt count is
    lost and the 4-digit code could be guessed by trying again and again.
    """


@dataclass(frozen=True)
class SideEffect:
    """Something to do after the transaction commits. Milestone 2 performs these."""

    kind: str
    order_id: int
    receipt_id: int | None = None
    rider_id: int | None = None  # the rider who had the job before


def _lock(session: Session, model, row_id: int):
    session.flush()
    return session.execute(
        select(model).where(model.id == row_id).with_for_update().execution_options(populate_existing=True)
    ).scalar_one()


def _record(
    session: Session,
    order: Order,
    *,
    kind: str = EventKind.TRANSITION,
    from_status: str | None,
    to_status: str,
    actor: str,
    actor_id: Any,
    at: datetime,
    data: dict[str, Any],
) -> None:
    session.add(
        OrderEvent(
            order_id=order.id,
            kind=str(kind),
            from_status=from_status,
            to_status=str(to_status),
            actor=str(actor),
            actor_id=None if actor_id is None else str(actor_id),
            at=at,
            data=data,
        )
    )


def _effects(
    order: Order, to_status: str, issued: list, from_status: str | None = None, taken_from: int | None = None
) -> list[SideEffect]:
    names = {
        S.BOOKED: ["notify_customer_booked"],
        S.READY: ["notify_riders_job_available"],
        S.ASSIGNED: ["notify_rider_assigned", "notify_merchant_rider_assigned"],
        S.PICKED_UP: ["notify_customer_picked_up"],
        S.DELIVERED: [],
        S.FAILED: ["notify_admin_delivery_failed"],
        S.CANCELLED: ["notify_order_cancelled"],
    }[S(to_status)]
    if to_status == S.READY and from_status != S.BOOKED:
        names = ["notify_riders_job_back"]
    effects = [SideEffect(name, order.id) for name in names]
    if taken_from is not None:
        effects.insert(0, SideEffect("notify_rider_job_taken", order.id, rider_id=taken_from))
    effects += [SideEffect("send_receipt", order.id, receipt.id) for receipt in issued]
    return effects


def create_order(
    session: Session,
    merchant: Merchant,
    *,
    customer_name: str,
    customer_phone: str,
    package: str,
    drop_text: str | None = None,
    drop_lat: float | None = None,
    drop_lng: float | None = None,
    cod_ugx: int = 0,
    notes: str | None = None,
    customer_agreed_at: datetime | None = None,
    at: datetime | None = None,
) -> tuple[Order, list[SideEffect]]:
    """(new) -> BOOKED, by the merchant. Uses one drop from the merchant's plan."""
    at = at or utcnow()
    if not isinstance(cod_ugx, int) or isinstance(cod_ugx, bool) or cod_ugx < 0:
        raise TransitionConditionFailed("bad_cod_amount", "cod_ugx must be a whole number of UGX, zero or more")
    customer_phone = normalize_phone(customer_phone)

    with session.begin_nested():
        merchant = _lock(session, Merchant, merchant.id)
        if merchant.status != MerchantStatus.ACTIVE or not merchant.active:
            raise TransitionConditionFailed("merchant_not_active")
        refusal = plans.drop_refusal(merchant, at)
        if refusal:
            raise TransitionConditionFailed(refusal)

        number = session.execute(select(order_code_seq.next_value())).scalar_one()
        order = Order(
            code=f"MNI-{number:04d}",
            merchant_id=merchant.id,
            customer_name=customer_name,
            customer_phone=customer_phone,
            drop_text=drop_text,
            drop_lat=drop_lat,
            drop_lng=drop_lng,
            package=package,
            cod_ugx=cod_ugx,
            notes=notes,
            customer_agreed_at=customer_agreed_at,
            drop_code=f"{secrets.randbelow(10_000):04d}",
            tracking_token=secrets.token_urlsafe(16),
            status=S.BOOKED,
            drop_used=False,
            created_at=at,
            updated_at=at,
        )
        session.add(order)
        plans.use_drop(merchant, order)
        session.flush()
        _record(session, order, from_status=None, to_status=S.BOOKED, actor=A.MERCHANT,
                actor_id=merchant.id, at=at, data={})  # fmt: skip
        issued = receipts.issue_for_transition(session, order, S.BOOKED, at, {})
        session.flush()
    return order, _effects(order, S.BOOKED, issued)


def jobs_held(session: Session, rider_id: int) -> int:
    """Jobs the rider has accepted and not finished."""
    return session.execute(
        select(func.count(Order.id)).where(Order.rider_id == rider_id, Order.status.in_((S.ASSIGNED, S.PICKED_UP)))
    ).scalar_one()


def handed_back_by(session: Session, order: Order) -> set[int]:
    """Riders who gave this job back: it isn't offered to them again."""
    rows = session.execute(
        select(OrderEvent.actor_id).where(
            OrderEvent.order_id == order.id, OrderEvent.kind == EventKind.TRANSITION, OrderEvent.actor == A.RIDER,
            OrderEvent.from_status == S.ASSIGNED, OrderEvent.to_status == S.READY,
        )
    ).scalars()  # fmt: skip
    return {int(r) for r in rows if r}


def arrival(session: Session, order: Order, rider_id: int | None = None) -> CheckIn | None:
    """The rider's latest GPS check-in at the customer's place for this order, made since they
    last collected it (an earlier attempt's doesn't count). None if they haven't checked in."""
    rider_id = rider_id if rider_id is not None else order.rider_id
    if rider_id is None:
        return None
    collected = session.execute(
        select(func.max(OrderEvent.at)).where(
            OrderEvent.order_id == order.id, OrderEvent.kind == EventKind.TRANSITION,
            OrderEvent.to_status == S.PICKED_UP,
        )
    ).scalar()  # fmt: skip
    q = select(CheckIn).where(
        CheckIn.order_id == order.id, CheckIn.rider_id == rider_id, CheckIn.purpose == "arrival",
        CheckIn.done_at.is_not(None),
    )  # fmt: skip
    if collected is not None:
        q = q.where(CheckIn.done_at >= collected)
    return session.execute(q.order_by(CheckIn.done_at.desc()).limit(1)).scalar()


def _require_assigned_rider(order: Order, actor: str, actor_id: Any) -> None:
    if actor == A.RIDER and (actor_id is None or order.rider_id != actor_id):
        raise TransitionConditionFailed("not_assigned_rider", "only the rider assigned to this order can do this")


def _has_photo(session: Session, order: Order, kind: str) -> bool:
    photo = select(Media.id).where(Media.order_id == order.id, Media.kind == kind).limit(1)
    return session.execute(photo).scalar() is not None


def drop_code_attempts(session: Session, order: Order) -> int:
    """Wrong drop codes entered since the last admin reset."""
    last_reset = session.execute(
        select(func.coalesce(func.max(OrderEvent.id), 0)).where(
            OrderEvent.order_id == order.id, OrderEvent.kind == EventKind.DROP_CODE_RESET
        )
    ).scalar_one()
    return session.execute(
        select(func.count()).where(
            OrderEvent.order_id == order.id,
            OrderEvent.kind == EventKind.DROP_CODE_WRONG,
            OrderEvent.id > last_reset,
        )
    ).scalar_one()


def reset_drop_code_attempts(session: Session, order: Order, admin_id: str, at: datetime | None = None) -> None:
    """An admin unlocks an order after checking with the customer."""
    order = _lock(session, Order, order.id)
    _record(session, order, kind=EventKind.DROP_CODE_RESET, from_status=order.status, to_status=order.status,
            actor=A.ADMIN, actor_id=admin_id, at=at or utcnow(), data={})  # fmt: skip
    session.flush()


def _check_drop_code(session: Session, order: Order, code: Any, actor: str, actor_id: Any, at: datetime) -> None:
    attempts = drop_code_attempts(session, order)
    if attempts >= MAX_DROP_CODE_ATTEMPTS:
        raise DropCodeRejected("drop_code_locked", "too many wrong codes; an admin must unlock this order")
    given = "" if code is None else str(code).strip()
    if hmac.compare_digest(given.encode(), order.drop_code.encode()):
        return
    attempts += 1
    _record(session, order, kind=EventKind.DROP_CODE_WRONG, from_status=order.status, to_status=order.status,
            actor=actor, actor_id=actor_id, at=at, data={"attempt": attempts})  # fmt: skip
    locked = attempts >= MAX_DROP_CODE_ATTEMPTS
    if locked:
        session.add(AdminAlert(kind="drop_code_locked", order_id=order.id, rider_id=order.rider_id, at=at,
                               data={"order_code": order.code, "attempts": attempts}))  # fmt: skip
    session.flush()
    raise DropCodeRejected("drop_code_locked" if locked else "drop_code_wrong")


def transition(
    session: Session,
    order: Order,
    to_status: str,
    actor: str,
    actor_id: Any = None,
    data: dict[str, Any] | None = None,
    *,
    at: datetime | None = None,
) -> list[SideEffect]:
    """Move an order to `to_status`. The only way to change orders.status after booking.

    actor_id: the merchant's or rider's id, or the admin's identifier.
    data: to ASSIGNED by an admin needs {"rider_id": ...}, and may say where the parcel is with
          {"collect_from": "office"};
          ASSIGNED -> READY by the rider needs {"reason": one of HAND_BACK_REASONS};
          PICKED_UP -> DELIVERED needs {"drop_code": "1234"};
          PICKED_UP -> FAILED needs {"reason": one of FAIL_REASONS}.

    Raises InvalidTransition or TransitionConditionFailed. See DropCodeRejected: after that
    one the caller must commit.
    """
    at = at or utcnow()
    data = dict(data or {})
    try:
        to_status = S(to_status)
    except ValueError:
        raise InvalidTransition(f"unknown status {to_status!r}") from None

    # Lock the order row. Two riders accepting at once queue up here; the second then sees
    # ASSIGNED and is refused.
    order = _lock(session, Order, order.id)
    from_status = S(order.status)
    allowed = TRANSITIONS.get((from_status, to_status))
    if allowed is None:
        raise InvalidTransition(f"{order.code}: {from_status} -> {to_status} is not allowed")
    if actor not in allowed:
        raise InvalidTransition(f"{order.code}: {from_status} -> {to_status} can't be done by {actor}")

    if to_status == S.DELIVERED:
        # Checked outside the savepoint below, so a wrong attempt stays recorded.
        _require_assigned_rider(order, actor, actor_id)
        if not _has_photo(session, order, "delivery"):
            raise TransitionConditionFailed("delivery_photo_missing")
        _check_drop_code(session, order, data.pop("drop_code", None), actor, actor_id, at)

    previous = order.rider_id if from_status in (S.ASSIGNED, S.PICKED_UP) else None
    taken_from = None
    with session.begin_nested():
        if from_status == S.FAILED and to_status in (S.READY, S.ASSIGNED):
            # Another try after a failed one. Free while the order still holds its drop; if the
            # office gave the drop back (parcels.review_failure), it uses one, like a new booking.
            if not order.drop_used:
                merchant = _lock(session, Merchant, order.merchant_id)
                refusal = plans.drop_refusal(merchant, at)
                if refusal:
                    raise TransitionConditionFailed(refusal, f"{merchant.shop_name} has no drop for a re-delivery")
                plans.use_drop(merchant, order, at)
                data["drop_used_again"] = True
            order.parcel_return = ParcelReturn.REDELIVERY
        if previous is not None and to_status in (S.READY, S.ASSIGNED, S.CANCELLED):
            data["from_rider_id"] = previous
        if to_status == S.READY:
            if from_status == S.BOOKED:
                if order.drop_lat is None or order.drop_lng is None:
                    raise TransitionConditionFailed("drop_location_missing")
            else:
                # Back in the pool, no second drop used: after a failed attempt, or taken or given
                # back from a rider. A parcel that had left the shop is at the office.
                _require_assigned_rider(order, actor, actor_id)
                if actor == A.RIDER and data.get("reason") not in HAND_BACK_REASONS:
                    raise TransitionConditionFailed("hand_back_reason_missing")
                if from_status != S.ASSIGNED:
                    order.collect_from = AT_OFFICE
                order.rider_id = None
                if actor != A.RIDER:
                    taken_from = previous

        elif to_status == S.ASSIGNED:
            rider_id = actor_id if actor == A.RIDER else data.get("rider_id")
            rider = session.get(Rider, rider_id) if isinstance(rider_id, int) else None
            if rider is None or not rider.active:
                raise TransitionConditionFailed("rider_not_active", "that rider isn't active")
            at_office = data.get("collect_from") == AT_OFFICE
            if rider.id == previous and not (at_office and order.collect_from != AT_OFFICE):
                raise TransitionConditionFailed("same_rider", f"{rider.name} already has this job")
            if actor == A.RIDER:
                rider = _lock(session, Rider, rider.id)  # two accepts at once: counted one by one
                if jobs_held(session, rider.id) >= get_settings().max_jobs_per_rider:
                    raise TransitionConditionFailed("too_many_jobs")
            if at_office or from_status == S.FAILED:
                order.collect_from = AT_OFFICE
            elif from_status == S.PICKED_UP:
                order.collect_from = f"rider:{previous}"
            if rider.id != previous:
                taken_from = previous
            order.rider_id = rider.id
            data["collect_from"] = order.collect_from
            data["rider_id"] = rider.id

        elif to_status == S.PICKED_UP:
            _require_assigned_rider(order, actor, actor_id)
            if not _has_photo(session, order, "pickup"):
                raise TransitionConditionFailed("pickup_photo_missing")
            order.collect_from = None

        elif to_status == S.FAILED:
            _require_assigned_rider(order, actor, actor_id)
            if actor == A.RIDER and arrival(session, order, actor_id) is None:
                raise TransitionConditionFailed("arrival_missing", "check in at the customer's place first")
            if data.get("reason") not in FAIL_REASONS:
                raise TransitionConditionFailed("fail_reason_missing", f"reason must be one of {sorted(FAIL_REASONS)}")
            # The parcel's way back starts with the rider; the office reviews each failure anew.
            order.parcel_return, order.failure_review = ParcelReturn.WITH_RIDER, None
            # A free trial drop comes back at once: the shop gets a real second try, no review needed.
            merchant = _lock(session, Merchant, order.merchant_id)
            if merchant.plan == plans.TRIAL and plans.return_drop(merchant, order, at):
                order.failure_review = FailureReview.DROP_RETURNED
                data["trial_drop_returned"] = True

        elif to_status == S.CANCELLED:
            if actor == A.MERCHANT and actor_id != order.merchant_id:
                raise TransitionConditionFailed("not_order_merchant", "only the order's own merchant can cancel it")
            if actor == A.MERCHANT and order.collect_from is not None:
                raise TransitionConditionFailed("already_collected", "the parcel has already left the shop")
            merchant = _lock(session, Merchant, order.merchant_id)
            # We carried the parcel: the drop stays used.
            carried = from_status in (S.PICKED_UP, S.FAILED)
            data["drop_returned"] = False if carried else plans.return_drop(merchant, order, at)

        order.status = to_status
        order.updated_at = at
        _record(session, order, from_status=from_status, to_status=to_status, actor=actor,
                actor_id=actor_id, at=at, data=data)  # fmt: skip
        session.flush()
        issued = receipts.issue_for_transition(session, order, to_status, at, data)
    return _effects(order, to_status, issued, from_status, taken_from)
