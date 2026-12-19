"""The activity trace, for owners and admins alike: who signed in to the dashboard (or tried to),
who signed out, what each admin decided there, whose chat they read, every command sent to the
bot from an admin phone, money in and out (pawaPay payments, refunds), and who registered on
WhatsApp (shops and rider applications).

Dashboard events and WhatsApp commands are written to admin_events as they happen. The rest is
not copied: registrations are read from merchants and rider_applications, money from deposits
and refunds.

Sign-ins and anything suspicious are also sent to ADMIN_PHONES on WhatsApp (ALERTS): queued in
the session's outbox, so the caller sends them after committing (messaging.deliver)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.clock import KAMPALA
from app.config import get_settings
from app.messaging import outbox
from app.models import AdminEvent, Deposit, DepositStatus, Merchant, PlanRequest, Refund, RiderApplication

# Kept this long, whatever DATA_RETENTION_DAYS says: a year lets you look back at who had access.
ADMIN_EVENT_DAYS = 365

# kind -> (label, pill style, group)
KINDS: dict[str, tuple[str, str, str]] = {
    "signed_in": ("signed in", "ok", "sign-ins"),
    "two_step_set_up": ("set up authenticator", "ok", "sign-ins"),
    "signed_out": ("signed out", "", "sign-ins"),
    "refused": ("refused: not an admin", "bad", "sign-ins"),
    "google_failed": ("Google sign-in failed", "warn", "sign-ins"),
    "wrong_code": ("wrong code", "warn", "sign-ins"),
    "locked_out": ("locked out: 5 wrong codes", "bad", "sign-ins"),
    "two_step_reset": ("authenticator reset", "warn", "sign-ins"),
    "not_permitted": ("blocked: owners only", "bad", "actions"),
    "shop_approved": ("approved a shop", "ok", "actions"),
    "shop_turned_down": ("turned down a shop", "bad", "actions"),
    "payment_confirmed": ("confirmed a payment", "ok", "actions"),
    "payment_not_received": ("payment not received", "bad", "actions"),
    "rider_approved": ("approved a rider", "ok", "actions"),
    "rider_turned_down": ("turned down a rider", "bad", "actions"),
    "area_allowed": ("allowed a delivery outside Kampala", "ok", "actions"),
    "area_refused": ("refused a delivery outside Kampala", "bad", "actions"),
    "parcel_step": ("moved a failed parcel on", "", "actions"),
    "alerts_handled": ("marked alerts handled", "", "actions"),
    "failure_drop_returned": ("gave a failed delivery's drop back", "ok", "actions"),
    "failure_drop_kept": ("kept a failed delivery's drop used", "warn", "actions"),
    "signup_code": ("saved a sign-up's Kapso code", "", "actions"),
    "signup_activated": ("marked a sign-up activated", "ok", "actions"),
    "signup_dismiss": ("dismissed a sign-up", "", "actions"),
    "kapso_connected": ("connected Kapso inbox", "", "actions"),
    "kapso_removed": ("removed Kapso inbox", "", "actions"),
    "chat_read": ("read a chat", "", "actions"),
    "whatsapp_command": ("WhatsApp command", "", "whatsapp"),
    "whatsapp_command_refused": ("WhatsApp command refused", "warn", "whatsapp"),
    "payment_received": ("payment received", "ok", "money"),
    "refund": ("refund", "warn", "money"),
    "shop_registered": ("shop registered", "", "registrations"),
    "rider_applied": ("rider applied", "", "registrations"),
}
GROUPS = [("", "Everything"), ("sign-ins", "Sign-ins"), ("actions", "Dashboard actions"),
          ("whatsapp", "WhatsApp commands"), ("money", "Money"), ("registrations", "Registrations")]  # fmt: skip


# kind -> (WhatsApp text, optional). Optional ones are skipped quietly when WhatsApp can't deliver
# them (outside the 24-hour window with no template) instead of raising a "message not sent" alert.
# {who}, {device}, {ip}, {time} and the event's detail are filled in.
ALERTS: dict[str, tuple[str, bool]] = {
    "signed_in": ("🔐 Dashboard sign-in: {who}\n{device} · {ip} · {time}", True),
    "two_step_set_up": (
        "🔐 Dashboard: {who} set up an authenticator app (first sign-in, or after a reset)\n"
        "{device} · {ip} · {time}\nNot expected? Remove them from ADMIN_EMAILS now.", False),
    "refused": (
        "⚠️ Dashboard: someone tried to sign in as {who}, who is not an admin. They were refused.\n"
        "{device} · {ip} · {time}", False),
    "locked_out": (
        "⚠️ Dashboard: {who} was locked out after 5 wrong authenticator codes.\n{device} · {ip} · {time}\n"
        "If that wasn't them, their Google account may be in someone else's hands: "
        "remove them from ADMIN_EMAILS and ask them to change their Google password.", False),
    "two_step_reset": ("🔐 Dashboard: the authenticator app of {who} was reset from the command line · {time}", False),
    "not_permitted": ("⚠️ Dashboard: {who} (admin) tried to {action}. Only owners can. · {time}", True),
}
# The same warning about the same address is sent at most once in this long.
ALERT_QUIET = timedelta(minutes=30)


def client_ip(request: Request | None) -> str | None:
    """The browser's address. On Railway uvicorn takes it from the proxy's X-Forwarded-For
    (scripts/start-railway.sh)."""
    return request.client.host if request is not None and request.client else None


def record(
    session: Session, request: Request | None, kind: str, email: str | None, at: datetime, **detail: Any
) -> AdminEvent:
    event = AdminEvent(
        at=at, email=email.strip().lower() if email else None, kind=kind, ip=client_ip(request),
        user_agent=(request.headers.get("user-agent", "")[:300] or None) if request is not None else None,
        detail={k: v for k, v in detail.items() if v not in (None, "")},
    )  # fmt: skip
    session.add(event)
    session.flush()
    _alert(session, event)
    return event


class _Blank(dict):
    def __missing__(self, key: str) -> str:
        return "-"


def _alert(session: Session, event: AdminEvent) -> None:
    if event.kind not in ALERTS:
        return
    if event.kind != "signed_in":
        recent = session.execute(
            select(AdminEvent.id).where(
                AdminEvent.kind == event.kind,
                AdminEvent.email.is_(None) if event.email is None else AdminEvent.email == event.email,
                AdminEvent.at > event.at - ALERT_QUIET,
                AdminEvent.id != event.id,
            ).limit(1)
        ).first()
        if recent is not None:
            return
    template, optional = ALERTS[event.kind]
    text = template.format_map(_Blank({
        **{k: v for k, v in (event.detail or {}).items()},
        "who": event.email or "an unknown address", "device": device(event.user_agent),
        "ip": event.ip or "address unknown", "time": event.at.astimezone(KAMPALA).strftime("%d %b %H:%M"),
    }))  # fmt: skip
    for phone in get_settings().admin_phone_list:
        outbox(session).text(phone, text, optional=optional)


def device(user_agent: str | None) -> str:
    """'Chrome on Android' from a user-agent string; good enough to spot a strange device."""
    ua = user_agent or ""
    if not ua:
        return "-"
    browser = next((name for key, name in (
        ("Edg/", "Edge"), ("OPR/", "Opera"), ("SamsungBrowser", "Samsung Internet"), ("Firefox/", "Firefox"),
        ("Chrome/", "Chrome"), ("Safari/", "Safari"), ("curl/", "curl"), ("python", "a script"),
    ) if key in ua), "a browser")  # fmt: skip
    system = next((name for key, name in (
        ("Android", "Android"), ("iPhone", "iPhone"), ("iPad", "iPad"), ("Windows", "Windows"),
        ("Mac OS X", "Mac"), ("CrOS", "ChromeOS"), ("Linux", "Linux"),
    ) if key in ua), None)  # fmt: skip
    return f"{browser} on {system}" if system else browser


@dataclass
class Row:
    at: datetime
    kind: str
    who: str  # admin email, or the shop / applicant
    link: str | None = None
    ip: str | None = None
    device: str = "-"
    detail: dict[str, Any] = field(default_factory=dict)
    source: str = ""  # where it happened, when not a browser: WhatsApp, pawaPay

    @property
    def label(self) -> str:
        return KINDS.get(self.kind, (self.kind.replace("_", " "), "", ""))[0]

    @property
    def style(self) -> str:
        return KINDS.get(self.kind, ("", "", ""))[1]


def record_command(session: Session, phone: str, text: str, at: datetime, refused: str | None = None) -> None:
    """A command sent to the bot from an admin phone (ADMIN_PHONES)."""
    record(session, None, "whatsapp_command_refused" if refused else "whatsapp_command", None, at,
           by=phone, command=text[:300], refused=refused and refused[:200])  # fmt: skip


def _who(by: str | None) -> str:
    from app.bots.common import local_phone

    return local_phone(by) if by else "-"


def timeline(session: Session, group: str = "", email: str = "", limit: int = 300) -> list[Row]:
    """Newest first. group: '' (everything), or a key of GROUPS. email: one admin's doings."""
    rows: list[Row] = []
    email = email.strip().lower()
    if group not in ("registrations", "money"):
        q = select(AdminEvent).order_by(AdminEvent.at.desc(), AdminEvent.id.desc()).limit(limit)
        if group:
            q = q.where(AdminEvent.kind.in_([k for k, v in KINDS.items() if v[2] == group]))
        if email:
            q = q.where(AdminEvent.email == email)
        for e in session.execute(q).scalars():
            detail = dict(e.detail or {})
            by = detail.pop("by", None)
            rows.append(Row(e.at, e.kind, e.email or _who(by), None, e.ip, device(e.user_agent), detail,
                            "WhatsApp" if by else ""))  # fmt: skip
    if group in ("", "money"):
        refunds = (
            select(Refund, PlanRequest, Merchant)
            .join(PlanRequest, PlanRequest.id == Refund.plan_request_id)
            .join(Merchant, Merchant.id == PlanRequest.merchant_id)
            .order_by(Refund.created_at.desc()).limit(limit)
        )  # fmt: skip
        if email:
            refunds = refunds.where(Refund.requested_by == email)
        for r, req, m in session.execute(refunds).all():
            by = r.requested_by or "-"
            source = "dashboard" if "@" in by else "WhatsApp" if by.startswith("+") else "system"
            rows.append(Row(r.created_at, "refund", by if "@" in by else _who(by), f"/admin/merchants/{m.id}",
                            detail={"shop": m.shop_name, "amount": f"UGX {r.amount_ugx:,}",
                                    "how": "by hand" if r.method == "manual" else "pawaPay",
                                    "status": r.status.lower(), "reason": r.reason, "reference": req.momo_reference},
                            source=source))  # fmt: skip
        if not email:
            paid = (
                select(Deposit, PlanRequest, Merchant)
                .join(PlanRequest, PlanRequest.id == Deposit.plan_request_id)
                .join(Merchant, Merchant.id == PlanRequest.merchant_id)
                .where(Deposit.status == DepositStatus.COMPLETED, Deposit.completed_at.is_not(None))
                .order_by(Deposit.completed_at.desc()).limit(limit)
            )  # fmt: skip
            for d, req, m in session.execute(paid).all():
                rows.append(Row(d.completed_at, "payment_received", m.shop_name, f"/admin/merchants/{m.id}",
                                detail={"amount": f"UGX {d.amount_ugx:,}", "plan": req.plan.replace("_", " "),
                                        "reference": req.momo_reference}, source="pawaPay"))  # fmt: skip
    if group in ("", "registrations") and not email:
        shops = select(Merchant).where(~Merchant.phone.startswith("removed-"))
        for m in session.execute(shops.order_by(Merchant.created_at.desc()).limit(limit)).scalars():
            rows.append(Row(m.created_at, "shop_registered", m.shop_name, f"/admin/merchants/{m.id}",
                            detail={"owner": m.owner_name, "phone": m.phone}, source="WhatsApp"))  # fmt: skip
        apps = select(RiderApplication).where(RiderApplication.purged_at.is_(None))
        for a in session.execute(apps.order_by(RiderApplication.submitted_at.desc()).limit(limit)).scalars():
            rows.append(Row(a.submitted_at, "rider_applied", a.name, f"/admin/applications/{a.id}",
                            detail={"phone": a.phone, "status": a.status.lower()}, source="WhatsApp"))  # fmt: skip
    rows.sort(key=lambda r: r.at, reverse=True)
    return rows[:limit]


def admins_seen(session: Session) -> list[str]:
    """Every address that appears in the trace, for the filter."""
    q = select(AdminEvent.email).where(AdminEvent.email.is_not(None)).distinct().order_by(AdminEvent.email)
    return list(session.execute(q).scalars())
