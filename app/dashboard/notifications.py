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

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app import merchants as shops
from app import signups
from app.dashboard import data
from app.models import (
    AdminAlert,
    ApplicationStatus,
    Merchant,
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


def as_json(s: Summary) -> dict:
    return {
        "total": s.total,
        "alerts": s.open_alerts,
        "newest_alert_id": s.newest_alert_id,
        "queues": [
            {"key": q.key, "label": q.label if q.count == 1 else q.many, "count": q.count, "href": q.href}
            for q in s.queues if q.count
        ],
    }
