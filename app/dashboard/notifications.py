"""What needs tackling: the dashboard's notifications.

Two kinds of things wait for us:
- queues: shops to review, payments to confirm, rider applications, deliveries just outside the
  area, failed deliveries, sign-ups, shops that registered but haven't chosen a plan. They empty
  themselves when the work is done.
- alerts (admin_alerts): something went wrong or needs a look. Each stays open until someone
  marks it handled.

The total of both is the badge on every page; the badge checks again every 30 seconds.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Integer, func, or_, select, update
from sqlalchemy.orm import Session

from app import merchants as shops
from app import signups
from app.dashboard import data
from app.models import (
    AdminAlert,
    ApplicationStatus,
    Merchant,
    Order,
    PlanRequest,
    PlanRequestStatus,
    RiderApplication,
    Signup,
)


@dataclass
class Queue:
    key: str
    label: str  # one: "payment to confirm"
    many: str  # more: "payments to confirm"
    count: int
    href: str
    tone: str  # "bad" if money or a customer is waiting on us, else "warn"


@dataclass
class Summary:
    queues: list[Queue]
    open_alerts: int
    newest_alert_id: int

    @property
    def total(self) -> int:
        return sum(q.count for q in self.queues) + self.open_alerts


def open_alerts_query():
    """Alerts nobody has handled yet. Routine ones (a rider arrived, a parcel is back) are news,
    not work, and never count."""
    return select(AdminAlert).where(
        AdminAlert.resolved_at.is_(None),
        AdminAlert.kind.not_in(data.ROUTINE_ALERTS),
        ~AdminAlert.data.has_key("purged"),
    )


def summary(session: Session) -> Summary:
    count = lambda q: session.execute(q).scalar_one()  # noqa: E731
    queues = [
        Queue("payments", "payment to confirm", "payments to confirm", count(
            select(func.count(PlanRequest.id)).where(PlanRequest.status == PlanRequestStatus.PAYMENT_CLAIMED)
        ), "/admin/approvals#payments", "bad"),
        Queue("area", "delivery just outside the area", "deliveries just outside the area",
              len(data.area_reviews(session)),
              "/admin/approvals#area", "bad"),
        Queue("shops", "shop waiting for review", "shops waiting for review", count(
            select(func.count(Merchant.id)).where(data._waiting_for_review())
        ), "/admin/approvals#shops", "warn"),
        Queue("unchosen", "shop registered without a plan", "shops registered without a plan", count(
            select(func.count(Merchant.id)).where(shops.not_chosen())
        ), "/admin/approvals#unchosen", "warn"),
        Queue("failed", "failed delivery to deal with", "failed deliveries to deal with",
              len(data.failed_parcels(session)),
              "/admin/approvals#failed", "warn"),
        Queue("riders", "rider application", "rider applications", count(
            select(func.count(RiderApplication.id)).where(RiderApplication.status == ApplicationStatus.SUBMITTED)
        ), "/admin/approvals#riders", "warn"),
        Queue("signups", "sign-up waiting", "sign-ups waiting", count(
            select(func.count(Signup.id)).where(Signup.status.in_(signups.OPEN))
        ), "/admin/signups#waiting", "warn"),
    ]  # fmt: skip
    alerts = open_alerts_query().subquery()
    open_count, newest = session.execute(select(func.count(), func.max(alerts.c.id))).one()
    return Summary(queues, open_count, newest or 0)


def _shop_id():
    return AdminAlert.data["merchant_id"].astext.cast(Integer)


def open_about(
    session: Session, *, rider_id: int | None = None, order_id: int | None = None, merchant_id: int | None = None
) -> list[AdminAlert]:
    """The open alerts about one rider, delivery or shop (a shop's: its own and its deliveries')."""
    q = open_alerts_query()
    if rider_id is not None:
        q = q.where(AdminAlert.rider_id == rider_id)
    if order_id is not None:
        q = q.where(AdminAlert.order_id == order_id)
    if merchant_id is not None:
        q = q.where(or_(_shop_id() == merchant_id,
                        AdminAlert.order_id.in_(select(Order.id).where(Order.merchant_id == merchant_id))))  # fmt: skip
    return list(session.execute(q.order_by(AdminAlert.id.desc()).limit(100)).scalars())


def open_by(session: Session, subject: str, ids: list[int]) -> dict[int, list[AdminAlert]]:
    """For a list page: the open alerts of each rider, order or shop on it, newest first."""
    out: dict[int, list[AdminAlert]] = {}
    if not ids:
        return out
    q = open_alerts_query().order_by(AdminAlert.id.desc())
    if subject == "rider":
        rows = [(a.rider_id, a) for a in session.execute(q.where(AdminAlert.rider_id.in_(ids))).scalars()]
    elif subject == "order":
        rows = [(a.order_id, a) for a in session.execute(q.where(AdminAlert.order_id.in_(ids))).scalars()]
    else:
        owner = dict(session.execute(select(Order.id, Order.merchant_id).where(Order.merchant_id.in_(ids))).all())
        found = session.execute(q.where(or_(_shop_id().in_(ids), AdminAlert.order_id.in_(list(owner))))).scalars()
        rows = [(owner.get(a.order_id) or int((a.data or {}).get("merchant_id") or 0), a) for a in found]
    for key, a in rows:
        out.setdefault(key, []).append(a)
    return out


def sections(session: Session, s: Summary) -> dict[str, int]:
    """The badge next to each menu entry: what needs tackling there."""
    by = {q.key: q.count for q in s.queues}
    alerts = open_alerts_query().subquery()
    riders, orders = session.execute(
        select(func.count(alerts.c.rider_id), func.count(alerts.c.order_id))
    ).one()  # fmt: skip
    shops = session.execute(
        select(func.count())
        .select_from(alerts)
        .where(alerts.c.data.has_key("merchant_id"), alerts.c.order_id.is_(None))
    ).scalar_one()
    return {
        "approvals": sum(by[k] for k in ("payments", "area", "shops", "unchosen", "failed", "riders")),
        "signups": by["signups"],
        "orders": orders + by["area"] + by["failed"],
        "merchants": shops + by["payments"] + by["shops"] + by["unchosen"],
        "riders": riders + by["riders"],
    }


def open_alerts(session: Session, limit: int = 200) -> list[AdminAlert]:
    return list(session.execute(open_alerts_query().order_by(AdminAlert.id.desc()).limit(limit)).scalars())


def handled(session: Session, limit: int = 50) -> list[AdminAlert]:
    return list(
        session.execute(
            select(AdminAlert)
            .where(AdminAlert.resolved_at.is_not(None), AdminAlert.resolved_by != "before notifications")
            .order_by(AdminAlert.resolved_at.desc(), AdminAlert.id.desc())
            .limit(limit)
        ).scalars()
    )


def resolve(session: Session, ids: list[int], email: str, at: datetime) -> int:
    """Mark these alerts handled. Returns how many were still open."""
    if not ids:
        return 0
    result = session.execute(
        update(AdminAlert)
        .where(AdminAlert.id.in_(ids), AdminAlert.resolved_at.is_(None))
        .values(resolved_at=at, resolved_by=email)
    )
    return result.rowcount or 0


def as_json(s: Summary, by_section: dict[str, int] | None = None) -> dict:
    return {
        "total": s.total,
        "sections": by_section or {},
        "alerts": s.open_alerts,
        "newest_alert_id": s.newest_alert_id,
        "queues": [
            {"key": q.key, "label": q.label if q.count == 1 else q.many, "count": q.count, "href": q.href}
            for q in s.queues if q.count
        ],
    }
