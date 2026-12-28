"""What the dashboard pages show. Read-only queries; the pages never change data except
through the same functions the WhatsApp admin commands use."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import and_, false, func, or_, select, true
from sqlalchemy.orm import Session

from app import office, plans, service_area
from app.billing import AUTO_PREFIX
from app.clock import KAMPALA, kampala_date, kampala_day_bounds
from app.models import (
    AdminAlert,
    ApplicationStatus,
    AreaCheck,
    Bike,
    BikeCheck,
    BikePhoto,
    CheckIn,
    Conversation,
    Deposit,
    DepositStatus,
    Media,
    Merchant,
    MerchantStatus,
    Order,
    OrderEvent,
    OrderStatus,
    ParcelReturn,
    PlanRequest,
    PlanRequestStatus,
    Receipt,
    Refund,
    RefundStatus,
    Rider,
    RiderApplication,
    RiderEvent,
    Shift,
)
from app.payments.base import PROVIDER_NAMES
from app.phones import normalize_phone

PAID = (PlanRequestStatus.APPROVED, PlanRequestStatus.REFUNDED)

# --- Money ---------------------------------------------------------------------------------


@dataclass
class Money:
    pawapay: int = 0
    by_hand: int = 0
    refunded: int = 0

    @property
    def collected(self) -> int:
        return self.pawapay + self.by_hand

    @property
    def net(self) -> int:
        return self.collected - self.refunded


def money(session: Session, since: datetime | None = None, until: datetime | None = None) -> Money:
    """Plan payments received (through pawaPay, or by hand and approved by an admin) and
    refunds paid out, in [since, until)."""

    def window(column):
        conditions = []
        if since is not None:
            conditions.append(column >= since)
        if until is not None:
            conditions.append(column < until)
        return and_(true(), *conditions)

    pawapay = session.execute(
        select(func.coalesce(func.sum(Deposit.amount_ugx), 0)).where(
            Deposit.status == DepositStatus.COMPLETED, window(Deposit.completed_at)
        )
    ).scalar_one()
    by_hand = session.execute(
        select(func.coalesce(func.sum(PlanRequest.amount_ugx), 0)).where(
            PlanRequest.status.in_(PAID),
            ~PlanRequest.approved_by.startswith(AUTO_PREFIX),
            window(PlanRequest.approved_at),
        )
    ).scalar_one()
    refunded = session.execute(
        select(func.coalesce(func.sum(Refund.amount_ugx), 0)).where(
            Refund.status == RefundStatus.COMPLETED, window(Refund.completed_at)
        )
    ).scalar_one()
    return Money(int(pawapay), int(by_hand), int(refunded))


def money_periods(session: Session, now: datetime) -> list[tuple[str, Money]]:
    today = kampala_date(now)
    day_start, _ = kampala_day_bounds(today)
    month_start, _ = kampala_day_bounds(today.replace(day=1))
    week_start, _ = kampala_day_bounds(today - timedelta(days=6))
    return [
        ("Today", money(session, since=day_start)),
        ("Last 7 days", money(session, since=week_start)),
        ("This month", money(session, since=month_start)),
        ("All time", money(session)),
    ]


def daily_collected(session: Session, now: datetime, days: int = 30) -> list[tuple[date, int]]:
    """Money in per Kampala day, oldest first, for the bar chart."""
    today = kampala_date(now)
    out = []
    for back in range(days - 1, -1, -1):
        day = today - timedelta(days=back)
        start, end = kampala_day_bounds(day)
        out.append((day, money(session, since=start, until=end).collected))
    return out


def paid_with(session: Session, request: PlanRequest) -> str:
    if request.status not in PAID:
        return "-"
    if (request.approved_by or "").startswith(AUTO_PREFIX):
        deposit = session.execute(
            select(Deposit).where(Deposit.deposit_id == request.approved_by.removeprefix(AUTO_PREFIX))
        ).scalar_one_or_none()
        if deposit is not None:
            return f"{PROVIDER_NAMES.get(deposit.provider, 'Mobile Money')} {deposit.payer_phone}"
        return "pawaPay"
    return f"By hand (approved by {request.approved_by})"


# --- Overview --------------------------------------------------------------------------------


@dataclass
class Overview:
    awaiting_shops: int
    awaiting_payments: int
    awaiting_riders: int
    active_shops: int
    riders_on_shift: int
    open_orders: int
    delivered_today: int
    alerts: list[AdminAlert] = field(default_factory=list)
    arrivals: list[AdminAlert] = field(default_factory=list)  # today's routine ones (ROUTINE_ALERTS)


# Routine news (a rider arrived where expected): shown apart, so it never crowds out alerts.
ROUTINE_ALERTS = ("rider_arrived", "parcel_back", *office.ROUTINE)


@dataclass
class AreaReview:
    order: Order
    shop: Merchant
    check: service_area.Check


def area_reviews(session: Session) -> list[AreaReview]:
    """Deliveries whose customer is just outside the service area: an owner or admin decides."""
    rows = session.execute(
        select(Order, Merchant).join(Merchant, Merchant.id == Order.merchant_id)
        .where(Order.status == OrderStatus.BOOKED, Order.area_check == AreaCheck.REVIEW)
        .order_by(Order.updated_at, Order.id)
    ).all()  # fmt: skip
    return [AreaReview(o, m, service_area.check(o.drop_lat, o.drop_lng)) for o, m in rows if o.drop_lat is not None]


def failed_parcels(session: Session) -> list[tuple[Order, Merchant]]:
    """Failed deliveries the office still has to deal with: not reviewed yet, or the parcel not
    yet back with the shop (nor sent out again). Oldest first."""
    done = (ParcelReturn.BACK_WITH_SHOP, ParcelReturn.REDELIVERY)
    return list(
        session.execute(
            select(Order, Merchant).join(Merchant, Merchant.id == Order.merchant_id)
            .where(Order.status == OrderStatus.FAILED,
                   or_(Order.failure_review.is_(None), Order.parcel_return.is_(None), Order.parcel_return.not_in(done)))
            .order_by(Order.updated_at, Order.id)
        ).all()
    )  # fmt: skip


def payments_to_confirm(session: Session) -> list[tuple[PlanRequest, Merchant]]:
    """Hand payments a merchant says they sent, waiting for an admin to check the money arrived."""
    return list(
        session.execute(
            select(PlanRequest, Merchant)
            .join(Merchant, Merchant.id == PlanRequest.merchant_id)
            .where(PlanRequest.status == PlanRequestStatus.PAYMENT_CLAIMED)
            .order_by(PlanRequest.paid_claimed_at, PlanRequest.id)
        ).all()
    )


def claimed_request(session: Session, merchant: Merchant) -> PlanRequest | None:
    return session.execute(
        select(PlanRequest)
        .where(PlanRequest.merchant_id == merchant.id, PlanRequest.status == PlanRequestStatus.PAYMENT_CLAIMED)
        .order_by(PlanRequest.id.desc())
        .limit(1)
    ).scalar_one_or_none()


def _waiting_for_review():
    """Shops that paid, or took the free trial, and wait for an admin (app.merchants.waiting_for_review)."""
    return (Merchant.status == MerchantStatus.PENDING) & or_(
        Merchant.held_request_id.is_not(None), Merchant.trial_at.is_not(None)
    )


def overview(session: Session, now: datetime) -> Overview:
    day_start, day_end = kampala_day_bounds(kampala_date(now))
    count = lambda q: session.execute(q).scalar_one()  # noqa: E731
    return Overview(
        awaiting_shops=count(select(func.count(Merchant.id)).where(_waiting_for_review())),
        awaiting_payments=count(
            select(func.count(PlanRequest.id)).where(PlanRequest.status == PlanRequestStatus.PAYMENT_CLAIMED)
        ),
        awaiting_riders=count(
            select(func.count(RiderApplication.id)).where(RiderApplication.status == ApplicationStatus.SUBMITTED)
        ),
        active_shops=count(select(func.count(Merchant.id)).where(Merchant.status == MerchantStatus.ACTIVE)),
        riders_on_shift=count(select(func.count(Rider.id)).where(Rider.on_shift.is_(True), Rider.active.is_(True))),
        open_orders=count(
            select(func.count(Order.id)).where(
                Order.status.not_in((OrderStatus.DELIVERED, OrderStatus.CANCELLED, OrderStatus.FAILED))
            )
        ),
        delivered_today=count(
            select(func.count(OrderEvent.id)).where(
                OrderEvent.to_status == OrderStatus.DELIVERED, OrderEvent.kind == "transition",
                OrderEvent.at >= day_start, OrderEvent.at < day_end,
            )  # fmt: skip
        ),
        alerts=list(
            session.execute(
                select(AdminAlert)
                .where(~AdminAlert.data.has_key("purged"), AdminAlert.kind.not_in(ROUTINE_ALERTS),
                       AdminAlert.resolved_at.is_(None))
                .order_by(AdminAlert.id.desc())
                .limit(40)
            ).scalars()
        ),
        arrivals=list(
            session.execute(
                select(AdminAlert)
                .where(AdminAlert.kind.in_(ROUTINE_ALERTS), AdminAlert.at >= day_start)
                .order_by(AdminAlert.id.desc())
                .limit(50)
            ).scalars()
        ),
    )


# --- Merchants -------------------------------------------------------------------------------


def merchants(session: Session, status: str | None = None) -> list[Merchant]:
    q = select(Merchant).where(~Merchant.phone.startswith("removed-")).order_by(Merchant.id.desc())
    if status == "review":
        q = q.where(_waiting_for_review())
    elif status:
        q = q.where(Merchant.status == status)
    return list(session.execute(q.limit(500)).scalars())


def claimed_shop_ids(session: Session) -> set[int]:
    """Shops whose payment is waiting for us to confirm it."""
    return set(session.execute(
        select(PlanRequest.merchant_id).where(PlanRequest.status == PlanRequestStatus.PAYMENT_CLAIMED)
    ).scalars())  # fmt: skip


def merchant_tab_counts(session: Session) -> dict[str, int]:
    """How many shops each tab of the list holds."""
    live = ~Merchant.phone.startswith("removed-")
    by = dict(session.execute(select(Merchant.status, func.count()).where(live).group_by(Merchant.status)).all())
    review = session.execute(select(func.count()).select_from(Merchant).where(live, _waiting_for_review())).scalar_one()
    return {"": sum(by.values()), "review": review, **{k: int(v) for k, v in by.items()}}


def merchant_paid_totals(session: Session, ids: list[int]) -> dict[int, int]:
    if not ids:
        return {}
    rows = session.execute(
        select(PlanRequest.merchant_id, func.sum(PlanRequest.amount_ugx))
        .where(PlanRequest.merchant_id.in_(ids), PlanRequest.status == PlanRequestStatus.APPROVED)
        .group_by(PlanRequest.merchant_id)
    ).all()
    return {m: int(total) for m, total in rows}


@dataclass
class MerchantDetail:
    merchant: Merchant
    requests: list[tuple[PlanRequest, str]]  # with how it was paid
    deposits: list[Deposit]
    refunds: list[Refund]
    receipts: list[Receipt]
    orders: list[Order]
    order_counts: dict[str, int]
    bonus_now: int
    held: PlanRequest | None


def merchant_detail(session: Session, merchant: Merchant, now: datetime) -> MerchantDetail:
    requests = list(
        session.execute(
            select(PlanRequest).where(PlanRequest.merchant_id == merchant.id).order_by(PlanRequest.id.desc())
        ).scalars()
    )
    ids = [r.id for r in requests]
    deposits = (
        list(session.execute(select(Deposit).where(Deposit.plan_request_id.in_(ids)).order_by(Deposit.id.desc())).scalars())
        if ids else []
    )  # fmt: skip
    refunds = (
        list(session.execute(select(Refund).where(Refund.plan_request_id.in_(ids)).order_by(Refund.id.desc())).scalars())
        if ids else []
    )  # fmt: skip
    order_ids = select(Order.id).where(Order.merchant_id == merchant.id)
    receipts = list(
        session.execute(
            select(Receipt)
            .where(
                or_(
                    Receipt.plan_request_id.in_(ids) if ids else false(),
                    and_(Receipt.order_id.in_(order_ids), Receipt.recipient_role == "merchant"),
                    Receipt.recipient_phone == merchant.phone,
                )
            )
            .order_by(Receipt.id.desc())
            .limit(300)
        ).scalars()
    )
    counts = dict(
        session.execute(
            select(Order.status, func.count(Order.id)).where(Order.merchant_id == merchant.id).group_by(Order.status)
        ).all()
    )
    orders = list(
        session.execute(
            select(Order).where(Order.merchant_id == merchant.id).order_by(Order.id.desc()).limit(30)
        ).scalars()
    )
    held = session.get(PlanRequest, merchant.held_request_id) if merchant.held_request_id else None
    return MerchantDetail(
        merchant, [(r, paid_with(session, r)) for r in requests], deposits, refunds, receipts, orders, counts,
        plans.bonus_usable_now(merchant, now) if merchant.bonus_drops_left else 0, held,
    )  # fmt: skip


# --- Riders ----------------------------------------------------------------------------------


def riders(session: Session) -> list[Rider]:
    return list(
        session.execute(
            select(Rider).where(~Rider.phone.startswith("removed-")).order_by(Rider.on_shift.desc(), Rider.name)
        ).scalars()
    )


def jobs_in_hand(session: Session, rider_ids: list[int]) -> dict[int, int]:
    """Jobs each rider has accepted and not finished."""
    if not rider_ids:
        return {}
    return dict(session.execute(
        select(Order.rider_id, func.count(Order.id))
        .where(Order.rider_id.in_(rider_ids), Order.status.in_((OrderStatus.ASSIGNED, OrderStatus.PICKED_UP)))
        .group_by(Order.rider_id)
    ).all())  # fmt: skip


def bike_codes(session: Session) -> dict[int, str]:
    return dict(session.execute(select(Bike.id, Bike.code)).all())


def rider_application(session: Session, rider: Rider) -> RiderApplication | None:
    """The application this rider was approved from (its documents and photos), if they applied
    on WhatsApp. Riders added with /rider add have none."""
    return session.execute(
        select(RiderApplication)
        .where(RiderApplication.phone == rider.phone, RiderApplication.status == ApplicationStatus.APPROVED)
        .order_by(RiderApplication.id.desc())
        .limit(1)
    ).scalar()


def delivered_counts(session: Session, rider_ids: list[int]) -> dict[int, int]:
    if not rider_ids:
        return {}
    rows = session.execute(
        select(Order.rider_id, func.count(Order.id))
        .where(Order.rider_id.in_(rider_ids), Order.status == OrderStatus.DELIVERED)
        .group_by(Order.rider_id)
    ).all()
    return dict(rows)


def last_check_ins(session: Session, rider_ids: list[int]) -> dict[int, CheckIn]:
    if not rider_ids:
        return {}
    latest = (
        select(CheckIn.rider_id, func.max(CheckIn.done_at).label("at"))
        .where(CheckIn.rider_id.in_(rider_ids), CheckIn.done_at.is_not(None))
        .group_by(CheckIn.rider_id)
        .subquery()
    )
    rows = session.execute(
        select(CheckIn).join(latest, and_(CheckIn.rider_id == latest.c.rider_id, CheckIn.done_at == latest.c.at))
    ).scalars()
    return {c.rider_id: c for c in rows}


@dataclass
class ShiftRow:
    shift: Shift
    check_in: CheckIn | None
    delivered: int
    failed: int


@dataclass
class RiderDetail:
    rider: Rider
    bike: Bike | None
    shifts: list[ShiftRow]
    check_ins: list[CheckIn]
    deliveries: list[tuple[Order, datetime | None, str]]  # order, when it closed, shop
    events: list[RiderEvent]
    totals: dict[str, int]


def _closed_at(session: Session, order_ids: list[int]) -> dict[int, datetime]:
    if not order_ids:
        return {}
    rows = session.execute(
        select(OrderEvent.order_id, func.max(OrderEvent.at))
        .where(
            OrderEvent.order_id.in_(order_ids),
            OrderEvent.kind == "transition",
            OrderEvent.to_status.in_((OrderStatus.DELIVERED, OrderStatus.FAILED)),
        )
        .group_by(OrderEvent.order_id)
    ).all()
    return dict(rows)


def rider_detail(session: Session, rider: Rider) -> RiderDetail:
    shifts = list(
        session.execute(
            select(Shift).where(Shift.rider_id == rider.id).order_by(Shift.started_at.desc()).limit(40)
        ).scalars()
    )
    check_ins = list(
        session.execute(
            select(CheckIn)
            .where(CheckIn.rider_id == rider.id, CheckIn.done_at.is_not(None))
            .order_by(CheckIn.done_at.desc())
            .limit(60)
        ).scalars()
    )
    by_shift = {c.shift_id: c for c in reversed(check_ins) if c.shift_id}
    orders = list(
        session.execute(select(Order).where(Order.rider_id == rider.id).order_by(Order.id.desc()).limit(200)).scalars()
    )
    closed = _closed_at(session, [o.id for o in orders])
    shop_names = dict(
        session.execute(select(Merchant.id, Merchant.shop_name).where(Merchant.id.in_({o.merchant_id for o in orders})))
        .all()
    ) if orders else {}  # fmt: skip

    rows = []
    for s in shifts:
        end = s.ended_at or datetime.max.replace(tzinfo=KAMPALA)
        in_shift = [o for o in orders if o.id in closed and s.started_at <= closed[o.id] <= end]
        rows.append(ShiftRow(
            s, by_shift.get(s.id),
            sum(o.status == OrderStatus.DELIVERED for o in in_shift),
            sum(o.status == OrderStatus.FAILED for o in in_shift),
        ))  # fmt: skip
    events = list(
        session.execute(
            select(RiderEvent).where(RiderEvent.rider_id == rider.id).order_by(RiderEvent.id.desc()).limit(150)
        ).scalars()
    )
    totals = {
        "delivered": sum(o.status == OrderStatus.DELIVERED for o in orders),
        "failed": sum(o.status == OrderStatus.FAILED for o in orders),
        "shifts": session.execute(select(func.count(Shift.id)).where(Shift.rider_id == rider.id)).scalar_one(),
        "late": session.execute(
            select(func.count(Shift.id)).where(Shift.rider_id == rider.id, Shift.late_minutes > 0)
        ).scalar_one(),
    }
    return RiderDetail(
        rider, session.get(Bike, rider.bike_id) if rider.bike_id else None, rows, check_ins,
        [(o, closed.get(o.id), shop_names.get(o.merchant_id, "?")) for o in orders[:60]], events, totals,
    )  # fmt: skip


def live_riders(session: Session, now: datetime) -> list[dict]:
    """Riders on shift with where they last checked in (today's check-in, if any)."""
    on = list(session.execute(select(Rider).where(Rider.on_shift.is_(True), Rider.active.is_(True))).scalars())
    last = last_check_ins(session, [r.id for r in on])
    open_shifts = {
        s.rider_id: s
        for s in session.execute(
            select(Shift).where(Shift.ended_at.is_(None), Shift.rider_id.in_([r.id for r in on]))
        ).scalars()
    } if on else {}  # fmt: skip
    busy = dict(
        session.execute(
            select(Order.rider_id, Order.code).where(
                Order.rider_id.in_([r.id for r in on]),
                Order.status.in_((OrderStatus.ASSIGNED, OrderStatus.PICKED_UP)),
            )
        ).all()
    ) if on else {}  # fmt: skip
    out = []
    for r in on:
        c = last.get(r.id)
        shift = open_shifts.get(r.id)
        out.append({
            "id": r.id, "name": r.name,
            "lat": c.lat if c else None, "lng": c.lng if c else None,
            "checked_in_at": c.done_at.isoformat() if c else None,
            "accuracy_m": c.accuracy_m if c else None,
            "shift_started_at": shift.started_at.isoformat() if shift else None,
            "on_job": busy.get(r.id),
        })  # fmt: skip
    return out


def shop_pins(session: Session) -> list[dict]:
    """Pickup pins of live shops and of shops waiting for approval."""
    rows = session.execute(
        select(Merchant.id, Merchant.shop_name, Merchant.status, Merchant.pickup_lat, Merchant.pickup_lng).where(
            Merchant.status.in_((MerchantStatus.ACTIVE, MerchantStatus.PENDING)), Merchant.pickup_lat.is_not(None)
        )
    ).all()
    return [{"id": i, "name": n, "pending": st == MerchantStatus.PENDING, "lat": lat, "lng": lng}
            for i, n, st, lat, lng in rows]  # fmt: skip


# --- Payments, receipts, applications, conversations ----------------------------------------


def recent_requests(session: Session, limit: int = 200) -> list[tuple[PlanRequest, Merchant, str]]:
    rows = session.execute(
        select(PlanRequest, Merchant)
        .join(Merchant, Merchant.id == PlanRequest.merchant_id)
        .where(PlanRequest.status.in_(PAID + (PlanRequestStatus.PAYMENT_CLAIMED,)))
        .order_by(func.coalesce(PlanRequest.approved_at, PlanRequest.paid_claimed_at).desc())
        .limit(limit)
    ).all()
    return [(r, m, paid_with(session, r)) for r, m in rows]


def recent_deposits(session: Session, limit: int = 100) -> list[tuple[Deposit, PlanRequest, Merchant]]:
    return list(
        session.execute(
            select(Deposit, PlanRequest, Merchant)
            .join(PlanRequest, PlanRequest.id == Deposit.plan_request_id)
            .join(Merchant, Merchant.id == PlanRequest.merchant_id)
            .order_by(Deposit.id.desc())
            .limit(limit)
        ).all()
    )


def recent_refunds(session: Session, limit: int = 100) -> list[tuple[Refund, PlanRequest, Merchant]]:
    return list(
        session.execute(
            select(Refund, PlanRequest, Merchant)
            .join(PlanRequest, PlanRequest.id == Refund.plan_request_id)
            .join(Merchant, Merchant.id == PlanRequest.merchant_id)
            .order_by(Refund.id.desc())
            .limit(limit)
        ).all()
    )


# --- Deliveries --------------------------------------------------------------------------------


@dataclass
class OrderRow:
    order: Order
    shop: str
    rider: str | None
    photos: int


def orders_page(
    session: Session,
    status: str = "",
    q: str = "",
    before: int | None = None,
    limit: int = 100,
    merchant_id: int | None = None,
    rider_id: int | None = None,
) -> list[OrderRow]:
    query = (
        select(Order, Merchant.shop_name, Rider.name)
        .join(Merchant, Merchant.id == Order.merchant_id)
        .outerjoin(Rider, Rider.id == Order.rider_id)
        .order_by(Order.id.desc())
        .limit(limit)
    )
    if q:
        phone = ""
        with suppress(ValueError):
            phone = normalize_phone(q)
        query = query.where(or_(Order.code == q.upper(), Order.customer_phone == phone))
    elif status == "open":
        query = query.where(
            Order.status.not_in((OrderStatus.DELIVERED, OrderStatus.CANCELLED, OrderStatus.FAILED))
        )
    elif status:
        query = query.where(Order.status == status)
    if before:
        query = query.where(Order.id < before)
    if merchant_id:
        query = query.where(Order.merchant_id == merchant_id)
    if rider_id:
        query = query.where(Order.rider_id == rider_id)
    rows = session.execute(query).all()
    photos = dict(
        session.execute(
            select(Media.order_id, func.count(Media.id))
            .where(Media.order_id.in_([o.id for o, _, _ in rows]))
            .group_by(Media.order_id)
        ).all()
    )
    return [OrderRow(o, shop, rider, photos.get(o.id, 0)) for o, shop, rider in rows]


@dataclass
class LogLine:
    at: datetime
    what: str
    who: str
    detail: str = ""


@dataclass
class PhotoRow:
    media: Media
    rider: str | None


@dataclass
class OrderDetail:
    shop: Merchant
    rider: Rider | None
    parcel_at: str
    photos: list[PhotoRow]
    log: list[LogLine]
    receipts: list[Receipt]


def order_detail(session: Session, order: Order) -> OrderDetail:
    names = dict(session.execute(select(Rider.id, Rider.name)).all())
    shop = session.get(Merchant, order.merchant_id)

    def rider_name(raw) -> str:
        return names.get(int(raw), "a rider") if str(raw or "").isdigit() else "a rider"

    def place(raw: str | None) -> str:
        if not raw:
            return ""
        return "the office" if raw == "office" else rider_name(raw.removeprefix("rider:"))

    log = []
    for e in session.execute(
        select(OrderEvent).where(OrderEvent.order_id == order.id).order_by(OrderEvent.id)
    ).scalars():
        who = {
            "rider": lambda e=e: rider_name(e.actor_id),
            "merchant": lambda: shop.shop_name,
            "customer": lambda: "the customer",
            "admin": lambda e=e: f"office ({e.actor_id})" if e.actor_id else "office",
        }.get(e.actor, lambda e=e: e.actor)()
        d, details = e.data or {}, []
        if e.kind == "drop_code_wrong":
            what = "Wrong delivery code"
            details.append(f"try {d.get('attempt', '?')}")
        elif e.kind == "drop_code_reset":
            what = "Delivery code unlocked"
        elif e.kind == "arrived":
            what = "Checked in at the customer's (GPS)"
            metres = d.get("distance_m")
            details.append("no pin to compare" if metres is None else f"{metres} m from the pin")
            if d.get("far"):
                details.append("too far")
        elif e.kind == "parcel_return":
            what = {
                ParcelReturn.DROPPED_OFF: "Rider says the parcel is at the office (GPS)",
                ParcelReturn.RECEIVED: "Parcel received at the office",
                ParcelReturn.SHOP_COLLECTS: "Shop told to collect it at the office",
                ParcelReturn.WE_RETURN: "Shop told we're bringing it back",
                ParcelReturn.BACK_WITH_SHOP: "Parcel back with the shop",
            }.get(d.get("step"), "Parcel moved on")
            if d.get("distance_m") is not None:
                details.append(f"{d['distance_m']} m from the office" + (", too far" if d.get("far") else ""))
        elif e.kind == "failure_review":
            if d.get("decision") == "drop_returned" and d.get("drop_returned"):
                what = "Failure reviewed: drop given back"
            elif d.get("decision") == "drop_returned":
                what = "Failure reviewed: drop not given back (its plan had ended)"
            else:
                what = "Failure reviewed: drop kept used"
            if d.get("note"):
                details.append(str(d["note"]))
        elif e.to_status == OrderStatus.READY and e.from_status != OrderStatus.BOOKED:
            what = "Given back by the rider" if e.actor == "rider" else "Put back in the queue"
        else:
            what = {
                OrderStatus.BOOKED: "Booked",
                OrderStatus.READY: "Customer shared their location",
                OrderStatus.ASSIGNED: "Accepted" if e.actor == "rider" else f"Given to {rider_name(d.get('rider_id'))}",
                OrderStatus.PICKED_UP: "Collected",
                OrderStatus.DELIVERED: "Delivered: the customer's code was right",
                OrderStatus.FAILED: "Not delivered",
                OrderStatus.CANCELLED: "Cancelled",
            }[OrderStatus(e.to_status)]
        if d.get("reason"):
            details.append(f"reason: {str(d['reason']).replace('_', ' ')}")
        if d.get("from_rider_id") and e.actor != "rider":
            details.append(f"taken from {rider_name(d['from_rider_id'])}")
        if d.get("collect_from"):
            details.append(f"parcel with {place(d['collect_from'])}")
        if d.get("drop_returned") and e.kind == "transition":
            details.append("drop returned to the shop's plan")
        if d.get("drop_used_again"):
            details.append("used one of the shop's drops")
        if d.get("by_office"):
            details.append("marked by the office")
        log.append(LogLine(e.at, what, who, ", ".join(details)))
    for alert in session.execute(
        select(AdminAlert).where(AdminAlert.order_id == order.id, AdminAlert.kind.in_(("job_stuck", "parcel_not_back")))
    ).scalars():
        minutes = (alert.data or {}).get("minutes")
        what = "Not moving: the office was told"
        if alert.kind == "parcel_not_back":
            what = "Failed parcel not back at the office yet"
        log.append(LogLine(alert.at, what, "system", f"{minutes} min" if minutes else ""))
    log.sort(key=lambda line: line.at)

    photos = session.execute(select(Media).where(Media.order_id == order.id).order_by(Media.at, Media.id)).scalars()
    receipts = session.execute(select(Receipt).where(Receipt.order_id == order.id).order_by(Receipt.id)).scalars()
    return OrderDetail(
        shop, session.get(Rider, order.rider_id) if order.rider_id else None, place(order.collect_from),
        [PhotoRow(m, names.get(m.rider_id)) for m in photos], log, list(receipts),
    )  # fmt: skip


@dataclass
class BikeCheckRow:
    check: BikeCheck
    bike: str
    photos: list[int]


def bike_checks(session: Session, rider: Rider, limit: int = 30) -> list[BikeCheckRow]:
    """How the rider took and handed back bikes, with the photos."""
    rows = session.execute(
        select(BikeCheck, Bike.code).join(Bike, Bike.id == BikeCheck.bike_id)
        .where(BikeCheck.rider_id == rider.id).order_by(BikeCheck.id.desc()).limit(limit)
    ).all()  # fmt: skip
    photos: dict[int, list[int]] = {}
    for check_id, photo_id in session.execute(
        select(BikePhoto.bike_check_id, BikePhoto.id)
        .where(BikePhoto.bike_check_id.in_([c.id for c, _ in rows])).order_by(BikePhoto.id)
    ):  # fmt: skip
        photos.setdefault(check_id, []).append(photo_id)
    return [BikeCheckRow(c, code, photos.get(c.id, [])) for c, code in rows]


def receipts_page(session: Session, before: int | None, limit: int = 100) -> list[Receipt]:
    q = select(Receipt).order_by(Receipt.id.desc()).limit(limit)
    if before:
        q = q.where(Receipt.id < before)
    return list(session.execute(q).scalars())


def applications(session: Session) -> tuple[list[RiderApplication], list[RiderApplication]]:
    waiting = list(
        session.execute(
            select(RiderApplication)
            .where(RiderApplication.status == ApplicationStatus.SUBMITTED)
            .order_by(RiderApplication.id)
        ).scalars()
    )
    decided = list(
        session.execute(
            select(RiderApplication)
            .where(RiderApplication.status != ApplicationStatus.SUBMITTED)
            .order_by(RiderApplication.decided_at.desc().nulls_last())
            .limit(50)
        ).scalars()
    )
    return waiting, decided


STEP_LABELS = {
    "onb:": "Registering a shop",
    "plan:": "Choosing or paying for a plan",
    "book:": "Booking a delivery",
    "tin:": "Adding a tax number (TIN)",
    "app:": "Applying to ride",
    "r:": "Rider: on a job or handing over a bike",
    "c:": "Customer: sharing the drop-off",
}


def step_label(step: str | None) -> str:
    if not step:
        return "Idle"
    for prefix, label in STEP_LABELS.items():
        if step.startswith(prefix):
            return label
    return step.split(":")[0].capitalize()


def conversations(session: Session, limit: int = 200) -> list[tuple[Conversation, str]]:
    rows = list(
        session.execute(
            select(Conversation).order_by(Conversation.last_inbound_at.desc().nulls_last()).limit(limit)
        ).scalars()
    )
    phones = [c.phone for c in rows]
    names = dict(session.execute(select(Merchant.phone, Merchant.shop_name).where(Merchant.phone.in_(phones))).all())
    names.update(dict(session.execute(select(Rider.phone, Rider.name).where(Rider.phone.in_(phones))).all()))
    return [(c, names.get(c.phone, "")) for c in rows]


def name_for(session: Session, phone: str) -> str:
    """The shop or rider behind a phone, or ''."""
    for col, key in ((Merchant.shop_name, Merchant.phone), (Rider.name, Rider.phone)):
        name = session.execute(select(col).where(key == phone).limit(1)).scalar()
        if name:
            return name
    return ""
