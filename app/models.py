"""All tables. Statuses are plain strings guarded by CHECK constraints."""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Sequence,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base


class MerchantStatus(StrEnum):
    PENDING = "PENDING"  # registered; once paid, waiting for an admin to review the shop
    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"
    REJECTED = "REJECTED"  # an admin turned the shop down after review; the payment is refunded


class OrderStatus(StrEnum):
    BOOKED = "BOOKED"
    READY = "READY"
    ASSIGNED = "ASSIGNED"
    PICKED_UP = "PICKED_UP"
    DELIVERED = "DELIVERED"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class Actor(StrEnum):
    MERCHANT = "merchant"
    RIDER = "rider"
    CUSTOMER = "customer"
    ADMIN = "admin"
    SYSTEM = "system"


class EventKind(StrEnum):
    TRANSITION = "transition"
    DROP_CODE_WRONG = "drop_code_wrong"
    DROP_CODE_RESET = "drop_code_reset"
    ARRIVED = "arrived"  # the rider checked in (GPS) at the customer's place
    PARCEL_RETURN = "parcel_return"  # a step of a failed parcel's way back (orders.parcel_return)
    FAILURE_REVIEW = "failure_review"  # the office reviewed a failed delivery: drop back, or kept


class ParcelReturn(StrEnum):
    """Where a failed parcel is on its way back to the shop (orders.parcel_return)."""

    WITH_RIDER = "with_rider"  # the delivery failed; the rider still has it
    DROPPED_OFF = "dropped_off"  # the rider checked in at the office with it
    RECEIVED = "received"  # someone at the office has it in hand
    SHOP_COLLECTS = "shop_collects"  # the shop was told to collect it at the office
    WE_RETURN = "we_return"  # the shop was told we're bringing it back
    BACK_WITH_SHOP = "back_with_shop"  # the shop has it again: the end
    REDELIVERY = "redelivery"  # it went back in the queue for another try


class FailureReview(StrEnum):
    DROP_RETURNED = "drop_returned"
    DROP_KEPT = "drop_kept"


class Role(StrEnum):
    MERCHANT = "merchant"
    MERCHANT_PENDING = "merchant_pending"
    RIDER = "rider"
    CUSTOMER = "customer"
    UNKNOWN = "unknown"


class AreaCheck(StrEnum):
    """An order's delivery location against the service area (app/service_area.py)."""

    REVIEW = "review"  # just outside Kampala: waiting for an owner or admin
    ALLOWED = "allowed"  # just outside, and an owner or admin allowed it
    REFUSED = "refused"  # just outside, and an owner or admin refused it
    OUTSIDE = "outside"  # too far outside: refused automatically


class ApplicationStatus(StrEnum):
    SUBMITTED = "SUBMITTED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class PlanRequestStatus(StrEnum):
    AWAITING_PAYMENT = "AWAITING_PAYMENT"
    PAYMENT_CLAIMED = "PAYMENT_CLAIMED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    REFUNDED = "REFUNDED"


class DepositStatus(StrEnum):
    """pawaPay's deposit statuses, plus INITIATED: saved here before pawaPay is called."""

    INITIATED = "INITIATED"
    ACCEPTED = "ACCEPTED"
    PROCESSING = "PROCESSING"
    IN_RECONCILIATION = "IN_RECONCILIATION"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class RefundStatus(StrEnum):
    INITIATED = "INITIATED"
    ACCEPTED = "ACCEPTED"
    PROCESSING = "PROCESSING"
    IN_RECONCILIATION = "IN_RECONCILIATION"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class FiscalStatus(StrEnum):
    PENDING = "PENDING"
    ISSUED = "ISSUED"
    CANCELLED = "CANCELLED"


class FiscalKind(StrEnum):
    INVOICE = "invoice"  # the e-receipt (or e-invoice) for a plan sale
    CREDIT_NOTE = "credit_note"  # reverses it after a refund


class ReceiptType(StrEnum):
    PLAN_PURCHASE = "plan_purchase"
    BOOKING_CONFIRMATION = "booking_confirmation"
    DELIVERY_MERCHANT = "delivery_merchant"
    DELIVERY_CUSTOMER = "delivery_customer"
    DELIVERY_RIDER = "delivery_rider"
    FAILED_DELIVERY_MERCHANT = "failed_delivery_merchant"
    CASH_HANDOVER = "cash_handover"
    COD_PAYOUT = "cod_payout"
    RIDER_PAY = "rider_pay"
    VOID = "void"


# Plan keys live here (not in plans.py) so the CHECK constraints can use them.
PLAN_KEYS = (
    "daily_bronze",
    "daily_silver",
    "daily_gold",
    "weekly_bronze",
    "weekly_silver",
    "weekly_gold",
    "monthly_bronze",
    "monthly_silver",
    "monthly_gold",
    "bundle",
    "trial",  # the free trial: never bought, so no plan_requests row ever holds it
)
EXPECTED_DAILY_DROPS = ("1-2", "3-5", "6+")
MEDIA_KINDS = ("pickup", "delivery")
RECIPIENT_ROLES = ("merchant", "customer", "rider", "dispatcher")
WEBHOOK_KINDS = ("message", "status", "payment", "unknown")
REFUND_METHODS = ("pawapay", "manual")
ROTATION_GROUPS = ("A", "B")
SHIFT_KINDS = ("day", "evening", "extra")
SHIFT_START_SOURCES = ("message", "button", "job", "admin")
SHIFT_END_REASONS = ("button", "handover", "not_working", "idle", "day_end", "admin")
BIKE_CHECK_KINDS = ("return", "receive", "problem")


def _one_of(column: str, values) -> str:
    return f"{column} IN ({', '.join(repr(str(v)) for v in values)})"


order_code_seq = Sequence("order_code_seq", metadata=Base.metadata)
plan_request_ref_seq = Sequence("plan_request_ref_seq", metadata=Base.metadata)

TZDateTime = DateTime(timezone=True)


class Merchant(Base):
    __tablename__ = "merchants"
    __table_args__ = (
        CheckConstraint(_one_of("status", MerchantStatus), name="status"),
        CheckConstraint(_one_of("expected_daily_drops", EXPECTED_DAILY_DROPS), name="expected_daily_drops"),
        CheckConstraint(_one_of("plan", PLAN_KEYS), name="plan"),
        CheckConstraint("drops_left >= 0", name="drops_left_not_negative"),
        CheckConstraint("bonus_drops_left >= 0", name="bonus_drops_left_not_negative"),
        CheckConstraint("cardinality(priority_rider_ids) <= 2", name="max_two_priority_riders"),
        CheckConstraint("id_role IN ('owner', 'representative')", name="id_role"),
        CheckConstraint("id_type IN ('nin', 'other')", name="id_type"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    shop_name: Mapped[str] = mapped_column(Text)
    owner_name: Mapped[str] = mapped_column(Text)
    sells: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str] = mapped_column(String(16), unique=True)
    status: Mapped[str] = mapped_column(String(16), default=MerchantStatus.PENDING, server_default="PENDING")
    expected_daily_drops: Mapped[str | None] = mapped_column(String(8))
    pickup_text: Mapped[str | None] = mapped_column(Text)
    pickup_lat: Mapped[float | None] = mapped_column(Float)
    pickup_lng: Mapped[float | None] = mapped_column(Float)
    plan: Mapped[str | None] = mapped_column(String(32))
    plan_starts: Mapped[datetime | None] = mapped_column(TZDateTime)
    plan_ends: Mapped[datetime | None] = mapped_column(TZDateTime)
    drops_left: Mapped[int | None] = mapped_column(Integer)
    priority_rider_ids: Mapped[list[int]] = mapped_column(ARRAY(Integer), default=list, server_default="{}")
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # Optional. Only VAT-registered shops need it, so it never blocks sign-up.
    tin: Mapped[str | None] = mapped_column(String(16))
    privacy_accepted_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    # A renewal of the same plan paid before the current one ended: it starts when this one ends.
    queued_request_id: Mapped[int | None] = mapped_column(ForeignKey("plan_requests.id", use_alter=True))
    # Thank-you drops: given when a Monthly plan is renewed, from last month's unused drops,
    # usable in the first days of the new plan (until bonus_drops_until); they never carry over.
    # bonus_drops_given is how many were given, for the day-by-day schedule (plans.giveback_schedule).
    bonus_drops_given: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    bonus_drops_left: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    bonus_drops_until: Mapped[datetime | None] = mapped_column(TZDateTime)
    # Review of a new shop. Photos of what it sells (paths under MEDIA_DIR), sent at sign-up.
    sample_photos: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    # A new shop's paid plan, waiting for the review: it starts when an admin approves the shop.
    held_request_id: Mapped[int | None] = mapped_column(ForeignKey("plan_requests.id", use_alter=True))
    reviewed_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    reviewed_by: Mapped[str | None] = mapped_column(Text)
    review_note: Mapped[str | None] = mapped_column(Text)  # the reason, when turned down
    # When the shop took the free trial (plans.TRIAL): once per shop, ever. While the shop is
    # PENDING with this set and nothing paid, it waits for review and the trial starts on approval.
    trial_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    # When the free trial ended (or ends), kept for good: plan_ends is overwritten by the next plan.
    trial_ends: Mapped[datetime | None] = mapped_column(TZDateTime)
    # When the shop got the extra drops for a first Weekly, Monthly or Bundle plan after the
    # trial (plans.trial_extra_due): once per shop, ever.
    trial_extra_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    # The person behind the shop: its owner or a representative (app/bots/shop_id.py). Asked at
    # registration; shops from before are asked from the menu. Only the office sees them.
    id_role: Mapped[str | None] = mapped_column(String(16))  # owner | representative
    id_name: Mapped[str | None] = mapped_column(Text)
    id_type: Mapped[str | None] = mapped_column(String(8))  # nin | other (passport, refugee ID...)
    id_number: Mapped[str | None] = mapped_column(String(32))
    id_photo: Mapped[str | None] = mapped_column(Text)
    id_given_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class PlanNotice(Base):
    """A renewal reminder sent to a merchant, once per plan period (keyed by when it started)."""

    __tablename__ = "plan_notices"
    __table_args__ = (UniqueConstraint("merchant_id", "kind", "plan_starts"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    merchant_id: Mapped[int] = mapped_column(ForeignKey("merchants.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))  # low_drops | ending | ended
    plan_starts: Mapped[datetime] = mapped_column(TZDateTime)
    at: Mapped[datetime] = mapped_column(TZDateTime)


class Rider(Base):
    __tablename__ = "riders"
    __table_args__ = (CheckConstraint(_one_of("rotation_group", ROTATION_GROUPS), name="rotation_group"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(Text)
    phone: Mapped[str] = mapped_column(String(16), unique=True)
    on_shift: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    # Checked by the office before the rider is added (/rider add).
    permit_number: Mapped[str | None] = mapped_column(String(32))
    national_id: Mapped[str | None] = mapped_column(String(32))
    plate: Mapped[str | None] = mapped_column(String(16))
    # The office lets this rider work on their own motorbike (/rider ownbike). Otherwise they get
    # jobs only on a company bike they have checked over.
    own_bike: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    documents_checked_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    documents_checked_by: Mapped[str | None] = mapped_column(Text)
    privacy_accepted_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    # The roster: the bike this rider shares and their rotation group. Group A rides the day
    # shift in the first fortnight from ROTATION_START, group B the evening shift; they swap
    # every fortnight. No group: not rostered (works ad-hoc shifts without a company bike).
    bike_id: Mapped[int | None] = mapped_column(ForeignKey("bikes.id"), index=True)
    rotation_group: Mapped[str | None] = mapped_column(String(1))
    # The office excused this rider from the GPS check-in for this Kampala day (/checkin waive).
    checkin_waived_on: Mapped[date | None] = mapped_column(Date)
    # From the application: where they live, and who vouches for them.
    home_area: Mapped[str | None] = mapped_column(Text)
    guarantor_name: Mapped[str | None] = mapped_column(Text)
    guarantor_phone: Mapped[str | None] = mapped_column(String(16))


class Bike(Base):
    __tablename__ = "bikes"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(16), unique=True)  # e.g. EV-01
    plate: Mapped[str | None] = mapped_column(String(16))
    # Spiro's id for the bike, given to Spiro to locate or lock it.
    spiro_id: Mapped[str | None] = mapped_column(String(40))
    # Out of use since then: nobody gets jobs on it until /bike fixed. repair_by is an admin, or
    # "rider:<id>" for a problem a rider reported (that rider may still say it's safe to ride).
    repair_since: Mapped[datetime | None] = mapped_column(TZDateTime)
    repair_note: Mapped[str | None] = mapped_column(Text)
    repair_by: Mapped[str | None] = mapped_column(Text)
    active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())


class RiderApplication(Base):
    """Someone who applied on WhatsApp to ride with us. A Rider row is created only when an
    admin approves it (/rider approve)."""

    __tablename__ = "rider_applications"
    __table_args__ = (
        CheckConstraint(_one_of("status", ApplicationStatus), name="status"),
        Index("uq_rider_applications_one_open", "phone", unique=True,
              postgresql_where=text("status = 'SUBMITTED'")),  # fmt: skip
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    phone: Mapped[str] = mapped_column(String(16), index=True)
    status: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(Text)
    permit_number: Mapped[str | None] = mapped_column(String(32))
    national_id: Mapped[str | None] = mapped_column(String(32))
    plate: Mapped[str | None] = mapped_column(String(16))
    home_area: Mapped[str | None] = mapped_column(Text)
    guarantor_name: Mapped[str | None] = mapped_column(Text)
    guarantor_phone: Mapped[str | None] = mapped_column(String(16))
    # {"permit": path, "id": path, "selfie": path, "lc1": path}
    photos: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    privacy_accepted_at: Mapped[datetime] = mapped_column(TZDateTime)
    submitted_at: Mapped[datetime] = mapped_column(TZDateTime)
    decided_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    decided_by: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str | None] = mapped_column(Text)
    # Opens the review page (/a/<id>?k=...) that admins get a link to.
    review_token: Mapped[str] = mapped_column(String(64))
    purged_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class Shift(Base):
    """One stretch of work by one rider. Open while ended_at is NULL; a rider has at most one
    open shift. Rider.on_shift mirrors whether one is open."""

    __tablename__ = "shifts"
    __table_args__ = (
        CheckConstraint(_one_of("kind", SHIFT_KINDS), name="kind"),
        CheckConstraint(_one_of("start_source", SHIFT_START_SOURCES), name="start_source"),
        CheckConstraint(f"end_reason IS NULL OR {_one_of('end_reason', SHIFT_END_REASONS)}", name="end_reason"),
        CheckConstraint("(ended_at IS NULL) = (end_reason IS NULL)", name="ended_has_reason"),
        Index("uq_shifts_one_open", "rider_id", unique=True, postgresql_where=text("ended_at IS NULL")),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    rider_id: Mapped[int] = mapped_column(ForeignKey("riders.id"), index=True)
    bike_id: Mapped[int | None] = mapped_column(ForeignKey("bikes.id"))
    kind: Mapped[str] = mapped_column(String(8))  # day | evening (rostered) | extra
    day: Mapped[date] = mapped_column(Date, index=True)  # Kampala date the shift started
    scheduled_start: Mapped[datetime | None] = mapped_column(TZDateTime)
    scheduled_end: Mapped[datetime | None] = mapped_column(TZDateTime)
    started_at: Mapped[datetime] = mapped_column(TZDateTime)
    start_source: Mapped[str] = mapped_column(String(16))
    late_minutes: Mapped[int | None] = mapped_column(Integer)
    last_activity_at: Mapped[datetime] = mapped_column(TZDateTime)
    ended_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    end_reason: Mapped[str | None] = mapped_column(String(16))


class CheckIn(Base):
    """A GPS check-in: the rider opens a one-time link and the page reads the phone's GPS.
    Exact coordinates are kept CHECKIN_EXACT_DAYS, then rounded (PR 2)."""

    __tablename__ = "check_ins"

    id: Mapped[int] = mapped_column(primary_key=True)
    rider_id: Mapped[int] = mapped_column(ForeignKey("riders.id"), index=True)
    shift_id: Mapped[int | None] = mapped_column(ForeignKey("shifts.id"), index=True)
    purpose: Mapped[str] = mapped_column(String(16))  # shift_start | during_shift | arrival | parcel_return
    token: Mapped[str] = mapped_column(String(64), unique=True)
    requested_at: Mapped[datetime] = mapped_column(TZDateTime)
    expires_at: Mapped[datetime] = mapped_column(TZDateTime)
    reminded_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    done_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    lat: Mapped[float | None] = mapped_column(Float)
    lng: Mapped[float | None] = mapped_column(Float)
    accuracy_m: Mapped[float | None] = mapped_column(Float)
    # For the start of a shift on a company bike: was it at the office? NULL: not compared.
    at_office: Mapped[bool | None] = mapped_column(Boolean)
    # arrival (at the customer's) and parcel_return (a failed parcel back at the office): the order,
    # and how far the phone was from the customer's pin or the office (NULL: no pin to compare).
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"), index=True)
    distance_m: Mapped[int | None] = mapped_column(Integer)


class BikeCheck(Base):
    """The state of a bike as one rider hands it back (return: photos and battery) or the
    next one takes it (receive: fine, or a problem), or a problem reported during the shift."""

    __tablename__ = "bike_checks"
    __table_args__ = (
        CheckConstraint(_one_of("kind", BIKE_CHECK_KINDS), name="kind"),
        CheckConstraint("battery_pct IS NULL OR battery_pct BETWEEN 0 AND 100", name="battery_pct_range"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    bike_id: Mapped[int] = mapped_column(ForeignKey("bikes.id"), index=True)
    rider_id: Mapped[int] = mapped_column(ForeignKey("riders.id"), index=True)
    shift_id: Mapped[int | None] = mapped_column(ForeignKey("shifts.id"))
    kind: Mapped[str] = mapped_column(String(8))
    at: Mapped[datetime] = mapped_column(TZDateTime)
    battery_pct: Mapped[int | None] = mapped_column(Integer)
    ok: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    note: Mapped[str | None] = mapped_column(Text)
    # For a receive: the return check it follows, if any.
    after_check_id: Mapped[int | None] = mapped_column(ForeignKey("bike_checks.id"))


class BikePhoto(Base):
    __tablename__ = "bike_photos"

    id: Mapped[int] = mapped_column(primary_key=True)
    bike_check_id: Mapped[int] = mapped_column(ForeignKey("bike_checks.id"), index=True)
    url: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(TZDateTime)


class RiderEvent(Base):
    """The activity trail: who did what, when, on which bike, shift and order. Append-only
    (a database trigger). Holds ids and small facts only, never names, numbers or locations,
    so nothing in it ever needs deleting."""

    __tablename__ = "rider_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(TZDateTime, index=True)
    kind: Mapped[str] = mapped_column(String(40), index=True)
    rider_id: Mapped[int | None] = mapped_column(ForeignKey("riders.id"), index=True)
    bike_id: Mapped[int | None] = mapped_column(ForeignKey("bikes.id"))
    shift_id: Mapped[int | None] = mapped_column(ForeignKey("shifts.id"))
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    actor: Mapped[str] = mapped_column(String(16))  # rider | admin | system
    actor_id: Mapped[str | None] = mapped_column(Text)
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(_one_of("status", OrderStatus), name="status"),
        CheckConstraint("cod_ugx >= 0", name="cod_not_negative"),
        CheckConstraint("drop_code ~ '^[0-9]{4}$'", name="drop_code_four_digits"),
        CheckConstraint(_one_of("area_check", AreaCheck), name="area_check"),
        CheckConstraint(_one_of("parcel_return", ParcelReturn), name="parcel_return"),
        CheckConstraint(_one_of("failure_review", FailureReview), name="failure_review"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(16), unique=True)
    merchant_id: Mapped[int] = mapped_column(ForeignKey("merchants.id"), index=True)
    rider_id: Mapped[int | None] = mapped_column(ForeignKey("riders.id"), index=True)
    customer_name: Mapped[str] = mapped_column(Text)
    customer_phone: Mapped[str] = mapped_column(String(16), index=True)
    drop_text: Mapped[str | None] = mapped_column(Text)
    drop_lat: Mapped[float | None] = mapped_column(Float)
    drop_lng: Mapped[float | None] = mapped_column(Float)
    package: Mapped[str] = mapped_column(Text)
    cod_ugx: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    notes: Mapped[str | None] = mapped_column(Text)
    drop_code: Mapped[str] = mapped_column(String(4))
    tracking_token: Mapped[str] = mapped_column(String(64), unique=True)
    # When the shop told us this customer agreed to WhatsApp messages from us. NULL: they haven't,
    # so we don't write first; the shop sends them our link and they write to us.
    customer_agreed_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    status: Mapped[str] = mapped_column(String(16), index=True)
    # Where the rider collects the parcel once it has left the shop: "office", or "rider:<id>" when
    # the job was taken from a rider who already had it. NULL: at the shop, or on its way.
    collect_from: Mapped[str | None] = mapped_column(String(24))
    drop_used: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # Which drop it used: "plan" or "bonus" (a thank-you drop). NULL when it holds none.
    drop_kind: Mapped[str | None] = mapped_column(String(8))
    # NULL: the location is inside Kampala (or not shared yet). Otherwise an AreaCheck.
    area_check: Mapped[str | None] = mapped_column(String(8), index=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    # Set when the data clean-up removed the customer's pin, directions and the photos.
    purged_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    # A failed delivery: where the parcel is on its way back (ParcelReturn), and the office's
    # review (FailureReview; NULL: not reviewed yet). Both reset by each new failure.
    parcel_return: Mapped[str | None] = mapped_column(String(16), index=True)
    failure_review: Mapped[str | None] = mapped_column(String(16))


class OrderEvent(Base):
    """Append-only (enforced by a database trigger)."""

    __tablename__ = "order_events"
    __table_args__ = (
        CheckConstraint(_one_of("kind", EventKind), name="kind"),
        CheckConstraint(_one_of("actor", Actor), name="actor"),
        CheckConstraint(_one_of("to_status", OrderStatus), name="to_status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    # 'transition' rows are status changes. The other kinds record drop-code attempts;
    # for those, from_status and to_status are both the order's status at the time.
    kind: Mapped[str] = mapped_column(String(24), default=EventKind.TRANSITION, server_default="transition")
    from_status: Mapped[str | None] = mapped_column(String(16))
    to_status: Mapped[str] = mapped_column(String(16))
    actor: Mapped[str] = mapped_column(String(16))
    actor_id: Mapped[str | None] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")


class Media(Base):
    __tablename__ = "media"
    __table_args__ = (CheckConstraint(_one_of("kind", MEDIA_KINDS), name="kind"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    kind: Mapped[str] = mapped_column(String(16))
    rider_id: Mapped[int | None] = mapped_column(ForeignKey("riders.id"))  # who took it
    url: Mapped[str] = mapped_column(Text)
    at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (CheckConstraint(_one_of("role", Role), name="role"),)

    phone: Mapped[str] = mapped_column(String(16), primary_key=True)
    role: Mapped[str] = mapped_column(String(24))
    step: Mapped[str | None] = mapped_column(Text)
    context: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    last_inbound_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())


class PlanRequest(Base):
    __tablename__ = "plan_requests"
    __table_args__ = (
        CheckConstraint(_one_of("status", PlanRequestStatus), name="status"),
        CheckConstraint(_one_of("plan", PLAN_KEYS), name="plan"),
        CheckConstraint("amount_ugx > 0", name="amount_positive"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    merchant_id: Mapped[int] = mapped_column(ForeignKey("merchants.id"), index=True)
    plan: Mapped[str] = mapped_column(String(32))
    amount_ugx: Mapped[int] = mapped_column(Integer)
    momo_reference: Mapped[str] = mapped_column(String(32), unique=True)
    status: Mapped[str] = mapped_column(String(24), default=PlanRequestStatus.AWAITING_PAYMENT)
    paid_claimed_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    approved_by: Mapped[str | None] = mapped_column(Text)
    approved_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    # When the plan this payment bought starts: on approval, or when the current plan ends
    # for an early renewal.
    starts_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())


class Deposit(Base):
    """One attempt to collect a plan payment through pawaPay. A failed attempt can be
    followed by another for the same plan request, each with its own deposit_id."""

    __tablename__ = "deposits"
    __table_args__ = (
        CheckConstraint(_one_of("status", DepositStatus), name="status"),
        CheckConstraint("amount_ugx > 0", name="amount_positive"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    deposit_id: Mapped[str] = mapped_column(String(36), unique=True)  # UUIDv4, ours, sent to pawaPay
    plan_request_id: Mapped[int] = mapped_column(ForeignKey("plan_requests.id"), index=True)
    payer_phone: Mapped[str] = mapped_column(String(16))
    provider: Mapped[str] = mapped_column(String(32))  # MTN_MOMO_UGA | AIRTEL_OAPI_UGA
    amount_ugx: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24), index=True)
    failure_code: Mapped[str | None] = mapped_column(Text)
    provider_transaction_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class Refund(Base):
    __tablename__ = "refunds"
    __table_args__ = (
        CheckConstraint(_one_of("status", RefundStatus), name="status"),
        CheckConstraint(_one_of("method", REFUND_METHODS), name="method"),
        CheckConstraint("amount_ugx > 0", name="amount_positive"),
        CheckConstraint("(method = 'pawapay') = (deposit_id IS NOT NULL)", name="pawapay_has_deposit"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    refund_id: Mapped[str] = mapped_column(String(36), unique=True)
    plan_request_id: Mapped[int] = mapped_column(ForeignKey("plan_requests.id"), index=True)
    deposit_id: Mapped[int | None] = mapped_column(ForeignKey("deposits.id"))
    method: Mapped[str] = mapped_column(String(16))
    amount_ugx: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(24), index=True)
    failure_code: Mapped[str | None] = mapped_column(Text)
    reason: Mapped[str] = mapped_column(Text)
    requested_by: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class FiscalDocument(Base):
    """An EFRIS document we owe URA: the e-receipt for a plan sale, or the credit note that
    reverses it. Created PENDING the moment the money is in; ISSUED once URA's FDN is known.
    URA allows 24 hours between the sale and the upload."""

    __tablename__ = "fiscal_documents"
    __table_args__ = (
        CheckConstraint(_one_of("status", FiscalStatus), name="status"),
        CheckConstraint(_one_of("kind", FiscalKind), name="kind"),
        CheckConstraint(
            "status <> 'ISSUED' OR (fdn IS NOT NULL AND verification_code IS NOT NULL)", name="issued_has_fdn"
        ),
        UniqueConstraint("plan_request_id", "kind"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_request_id: Mapped[int] = mapped_column(ForeignKey("plan_requests.id"))
    kind: Mapped[str] = mapped_column(String(16))
    # What admins type in /fdn: the payment reference, plus "-CN" for a credit note.
    reference: Mapped[str] = mapped_column(String(40), unique=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    amount_ugx: Mapped[int] = mapped_column(Integer)
    fdn: Mapped[str | None] = mapped_column(Text)
    verification_code: Mapped[str | None] = mapped_column(Text)
    qr_code: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    last_error: Mapped[str | None] = mapped_column(Text)
    next_attempt_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    alerted_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    issued_by: Mapped[str | None] = mapped_column(Text)
    receipt_id: Mapped[int | None] = mapped_column(ForeignKey("receipts.id"))
    created_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    issued_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class JobRun(Base):
    """When each scheduled job last ran, so the worker runs daily jobs once a day."""

    __tablename__ = "job_runs"

    name: Mapped[str] = mapped_column(String(48), primary_key=True)
    last_run_at: Mapped[datetime] = mapped_column(TZDateTime)


class CashHandover(Base):
    __tablename__ = "cash_handovers"
    __table_args__ = (UniqueConstraint("rider_id", "date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    rider_id: Mapped[int] = mapped_column(ForeignKey("riders.id"))
    date: Mapped[date] = mapped_column(Date)
    expected_ugx: Mapped[int] = mapped_column(Integer)
    received_ugx: Mapped[int] = mapped_column(Integer)
    difference_ugx: Mapped[int] = mapped_column(Integer)
    rider_confirmed_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    dispatcher_confirmed_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    dispatcher_id: Mapped[str | None] = mapped_column(Text)
    notes: Mapped[str | None] = mapped_column(Text)


class CodPayout(Base):
    __tablename__ = "cod_payouts"
    __table_args__ = (CheckConstraint("amount_ugx > 0", name="amount_positive"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    merchant_id: Mapped[int] = mapped_column(ForeignKey("merchants.id"), index=True)
    date: Mapped[date] = mapped_column(Date)
    amount_ugx: Mapped[int] = mapped_column(Integer)
    momo_reference: Mapped[str] = mapped_column(String(64), unique=True)
    paid_by: Mapped[str] = mapped_column(Text)
    paid_at: Mapped[datetime] = mapped_column(TZDateTime)


_RECEIPT_LINKS = "num_nonnulls(order_id, plan_request_id, handover_id, payout_id)"


class Receipt(Base):
    """Append-only and hash-chained. A trigger rejects UPDATE (except setting sent_at once),
    DELETE and TRUNCATE. Create rows only through app.receipts.issue_receipt."""

    __tablename__ = "receipts"
    __table_args__ = (
        CheckConstraint(_one_of("type", ReceiptType), name="type"),
        CheckConstraint(_one_of("recipient_role", RECIPIENT_ROLES), name="recipient_role"),
        CheckConstraint(
            f"{_RECEIPT_LINKS} = 1 OR ({_RECEIPT_LINKS} = 0 AND type IN ('rider_pay', 'void'))",
            name="exactly_one_link",
        ),
        CheckConstraint(
            "(efris_fdn IS NULL AND efris_verification_code IS NULL) OR type = 'plan_purchase'",
            name="efris_only_on_plan_purchase",
        ),
        CheckConstraint(
            "type <> 'plan_purchase' OR (efris_fdn IS NOT NULL AND efris_verification_code IS NOT NULL)",
            name="plan_purchase_has_efris",
        ),
        CheckConstraint("(type = 'void') = (voids_receipt_id IS NOT NULL)", name="void_points_at_a_receipt"),
        Index("ix_receipts_order_id", "order_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(16), unique=True)
    type: Mapped[str] = mapped_column(String(32))
    recipient_role: Mapped[str] = mapped_column(String(16))
    recipient_phone: Mapped[str | None] = mapped_column(String(16))
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    plan_request_id: Mapped[int | None] = mapped_column(ForeignKey("plan_requests.id"))
    handover_id: Mapped[int | None] = mapped_column(ForeignKey("cash_handovers.id"))
    payout_id: Mapped[int | None] = mapped_column(ForeignKey("cod_payouts.id"))
    amount_ugx: Mapped[int | None] = mapped_column(Integer)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    efris_fdn: Mapped[str | None] = mapped_column(Text)
    efris_verification_code: Mapped[str | None] = mapped_column(Text)
    voids_receipt_id: Mapped[int | None] = mapped_column(ForeignKey("receipts.id"), unique=True)
    view_token: Mapped[str] = mapped_column(String(64))
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))
    issued_at: Mapped[datetime] = mapped_column(TZDateTime)
    sent_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class WebhookEvent(Base):
    __tablename__ = "webhook_events"
    __table_args__ = (CheckConstraint(_one_of("kind", WEBHOOK_KINDS), name="kind"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # A message's wamid, or "<wamid>:<status>" for a status update. Unique, so a retried
    # webhook is stored and processed once.
    provider_message_id: Mapped[str | None] = mapped_column(Text, unique=True)
    kind: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")
    received_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    raw: Mapped[dict[str, Any]] = mapped_column(JSONB)
    processed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    error: Mapped[str | None] = mapped_column(Text)


class AdminUser(Base):
    """Someone allowed into the web dashboard: their Google address is in ADMIN_EMAILS.
    The row holds their authenticator-app secret (two-step login)."""

    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True)
    totp_secret: Mapped[str | None] = mapped_column(String(64))
    totp_enabled_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    # The last 30-second step a code was accepted for, so one code can't be used twice.
    totp_last_step: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    last_login_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class AdminSession(Base):
    """A signed-in browser. The cookie holds a random token; only its SHA-256 is stored."""

    __tablename__ = "admin_sessions"

    id: Mapped[int] = mapped_column(primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    admin_id: Mapped[int] = mapped_column(ForeignKey("admin_users.id", ondelete="CASCADE"), index=True)
    csrf_token: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(TZDateTime)
    last_seen_at: Mapped[datetime] = mapped_column(TZDateTime)
    expires_at: Mapped[datetime] = mapped_column(TZDateTime)
    # Set once the authenticator code is entered; until then only the code page opens.
    mfa_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    failed_codes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class SignupStatus(StrEnum):
    NEW = "NEW"  # from the website, waiting for an admin to activate them on the sandbox
    CODE_SENT = "CODE_SENT"  # added in Kapso; the activation code was sent to them
    ACTIVATED = "ACTIVATED"  # they have written to the bot
    DISMISSED = "DISMISSED"


SIGNUP_KINDS = ("shop", "rider")


class Signup(Base):
    """Someone who asked on menions.com to start as a shop or a rider. While the bot runs on Kapso's
    sandbox an admin activates their number by hand; once they write to the bot it's done."""

    __tablename__ = "signups"
    __table_args__ = (
        CheckConstraint(_one_of("kind", SIGNUP_KINDS), name="kind"),
        CheckConstraint(_one_of("status", SignupStatus), name="status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(8))
    name: Mapped[str] = mapped_column(Text)
    phone: Mapped[str] = mapped_column(String(16), index=True)
    shop_name: Mapped[str | None] = mapped_column(Text)
    sells: Mapped[str | None] = mapped_column(Text)
    area: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(12), default=SignupStatus.NEW, server_default="NEW", index=True)
    code: Mapped[str | None] = mapped_column(Text)  # what the person sends Kapso to activate
    agreed_at: Mapped[datetime] = mapped_column(TZDateTime)
    created_at: Mapped[datetime] = mapped_column(TZDateTime)
    handled_by: Mapped[str | None] = mapped_column(Text)
    handled_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    activated_at: Mapped[datetime | None] = mapped_column(TZDateTime)


class AppSetting(Base):
    """Small values set from the dashboard, such as the Kapso inbox address."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())


class AdminAlert(Base):
    """Things a human must look at: the dashboard's notifications. Open until someone marks it
    handled (resolved_at, resolved_by: their email)."""

    __tablename__ = "admin_alerts"
    __table_args__ = (Index("ix_admin_alerts_open", "id", postgresql_where=text("resolved_at IS NULL")),)

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(48), index=True)
    order_id: Mapped[int | None] = mapped_column(ForeignKey("orders.id"))
    rider_id: Mapped[int | None] = mapped_column(ForeignKey("riders.id"))
    data: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    at: Mapped[datetime] = mapped_column(TZDateTime, server_default=func.now())
    resolved_at: Mapped[datetime | None] = mapped_column(TZDateTime)
    resolved_by: Mapped[str | None] = mapped_column(String(254))


class AdminEvent(Base):
    """The dashboard's security trace: sign-ins (and refused or failed ones), sign-outs and
    every decision an admin took there. Kept ADMIN_EVENT_DAYS (privacy.purge_old_data)."""

    __tablename__ = "admin_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(TZDateTime, index=True)
    # The Google address, also for refused ones (someone not in ADMIN_EMAILS tried).
    email: Mapped[str | None] = mapped_column(String(254), index=True)
    kind: Mapped[str] = mapped_column(String(32), index=True)
    ip: Mapped[str | None] = mapped_column(String(64))
    user_agent: Mapped[str | None] = mapped_column(String(300))
    detail: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
