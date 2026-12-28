"""Turns admin_alerts rows into short cards for the overview: a plain title, one line of what
happened, who or what it concerns, and the time. Repeats of the same thing (say, five messages to
the same phone that couldn't be sent) are folded into one card with a count; the full texts stay
behind a "show" toggle."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app import office
from app.bots.common import local_phone
from app.models import AdminAlert


@dataclass
class Card:
    kind: str
    tone: str  # "ok", "warn" or "bad"
    title: str
    summary: str
    subject: str  # who or what it is about ("0780 448611", "order MNI-0004"); "" if nothing
    at: datetime
    count: int = 1
    details: list[str] = field(default_factory=list)
    ids: list[int] = field(default_factory=list)  # the alerts folded into this card, to mark them handled
    href: str = ""  # the page it is about: the delivery, the rider or the shop


NOT_SENT = "Outside the 24-hour window: they haven't written to us in the last day, and no template is set up."


# What to do about the WhatsApp (Meta) errors we have met.
# All codes: developers.facebook.com/docs/whatsapp/cloud-api/support/error-codes
WHATSAPP_HINTS = {
    131031: "Meta has locked the WhatsApp Business account or the number's registration: check WhatsApp Manager "
    "and Account Quality, or reconnect the number in Kapso.",
    131047: "More than 24 hours since they last wrote: only a template can reach them.",
    131026: "The number can't receive the message (not on WhatsApp, or an old app).",
    131056: "Too many messages to the same number in a short time.",
    131049: "Meta held it back to protect the number's quality.",
    130472: "The person is part of a Meta experiment and can't be messaged right now.",
}


def _whatsapp_error(error: Any) -> tuple[int | None, str, str]:
    """(code, title, details) from what Kapso/Meta reported: a dict, or text if it came as a string."""
    if isinstance(error, dict):
        try:
            code = int(error.get("code"))
        except (TypeError, ValueError):
            code = None
        title = str(error.get("title") or error.get("message") or "WhatsApp reported it as failed")
        data = error.get("error_data")
        details = str(data.get("details") or "") if isinstance(data, dict) else ""
        if details.rstrip(".") == title.rstrip("."):
            details = ""
        return code, title.rstrip("."), details
    text = str(error or "").strip()
    return None, (text[:120] or "WhatsApp reported it as failed").rstrip("."), text if len(text) > 120 else ""


def _phone(data: dict[str, Any]) -> str:
    p = str(data.get("phone") or "")
    return local_phone(p) if p else ""


def _ugx(v: Any) -> str:
    try:
        return f"UGX {int(v):,}"
    except (TypeError, ValueError):
        return str(v)


def _card(a: AdminAlert) -> Card:
    d = dict(a.data or {})
    kind = a.kind
    order = f"order {d['order_code']}" if d.get("order_code") else ""

    def card(tone: str, title: str, summary: str, subject: str = "", details: list[str] | None = None) -> Card:
        return Card(kind, tone, title, summary, subject, a.at, details=details or [], ids=[a.id], href=href(a))

    if kind == "message_not_sent":
        return card("warn", "WhatsApp message not sent",
                    NOT_SENT,
                    _phone(d), [d["text"]] if d.get("text") else [])  # fmt: skip
    if kind == "message_send_error":
        return card("bad", "WhatsApp message failed", "Sending raised an error.", _phone(d),
                    [d["error"]] if d.get("error") else [])  # fmt: skip
    if kind == "message_failed":
        code, what, more = _whatsapp_error(d.get("error"))
        hint = WHATSAPP_HINTS.get(code, "")
        return card("bad", "WhatsApp refused a message", f"{what}. {hint}".strip(),
                    f"error {code}" if code else "", [more] if more else [])  # fmt: skip
    if kind == "drop_code_locked":
        return card("bad", "Delivery code locked", f"{d.get('attempts', 3)} wrong codes. Call the customer, then /unlock.",  # noqa: E501
                    order)  # fmt: skip
    if kind == "area_review":
        outside = f"The customer is {d.get('metres_outside', '?')} m outside the area."
        return card("warn", "Just outside Kampala", f"{outside} Allow or refuse it in Approvals.", order)
    if kind == "no_rider_on_shift":
        return card("warn", "No rider on shift", "An order is ready but no rider could be offered it.", order)
    if kind == "job_stuck":
        what = {"READY": "No rider has taken it", "ASSIGNED": "The rider hasn't collected it"}.get(
            d.get("status"), "The rider hasn't delivered it"
        )
        return card("warn", "Job not moving", f"{what} after {d.get('minutes', '?')} minutes.", order)
    if kind in ("rider_arrived", "arrival_far"):
        far = kind == "arrival_far"
        where = f"{d.get('distance_m')} m" if d.get("distance_m") is not None else "?"
        if d.get("distance_m") is not None and d["distance_m"] >= 1000:
            where = f"{d['distance_m'] / 1000:.1f} km"
        who, customer = d.get("rider") or "The rider", d.get("customer") or "the customer"
        if d.get("distance_m") is not None:
            summary = f"{who} checked in {where} from {customer}'s pin"
        else:
            summary = f"{who} checked in (no pin to compare)"
        if far:
            summary += ": too far to be there. Check before reviewing a failure."
        return card("bad" if far else "ok", "Rider far from the customer" if far else "Rider arrived", summary, order)
    if kind in ("parcel_back", "parcel_back_far"):
        far = kind == "parcel_back_far"
        summary = f"{d.get('rider') or 'The rider'} says the failed parcel is at the office. Confirm you have it."
        if far:
            summary = (f"{d.get('rider') or 'The rider'} tapped Parcel at office {d.get('distance_m', '?')} m from the "
                       "office. Don't confirm until you have it.")  # fmt: skip
        return card("bad" if far else "ok", "Parcel brought back" if not far else "Parcel 'back' far from the office",
                    summary, order)  # fmt: skip
    if kind == "parcel_not_back":
        return card("warn", "Failed parcel not back",
                    f"Still with {d.get('rider') or 'the rider'} {d.get('minutes', '?')} minutes after it failed.",
                    order)  # fmt: skip
    if kind == "media_not_persistent":
        return card("bad", "Photos are not being kept",
                    f"The photo folder ({d.get('media_dir') or '?'}) is not on a Railway volume, so every deploy "
                    "deletes all photos. Attach a volume at /data and set MEDIA_DIR=/data/media.")  # fmt: skip
    if kind == "efris_overdue":
        return card("warn", "URA e-receipt overdue", "Issue it on URA's portal, then send /fdn.",
                    str(d.get("reference") or ""))  # fmt: skip
    if kind == "efris_unrecorded":
        return card("warn", "URA e-receipt not recorded", f"FDN {d.get('fdn') or '-'} came back but wasn't saved.",
                    str(d.get("reference") or ""))  # fmt: skip
    if kind == "payment_amount_mismatch":
        return card("bad", "Payment amount didn't match",
                    f"Expected {_ugx(d.get('expected'))}, received {d.get('currency', '')} {d.get('amount', '')}. "
                    "Plan not started.",
                    str(d.get("deposit_id") or "")[:13])  # fmt: skip
    if kind == "extra_payment":
        return card("bad", "Extra payment received", "Paid again for a plan that was already settled. Refund it.",
                    str(d.get("reference") or ""))  # fmt: skip
    if kind == "cash_handover_difference":
        return card("bad", "Cash handover difference",
                    f"Expected {_ugx(d.get('expected_ugx'))}, received {_ugx(d.get('received_ugx'))}.",
                    str(d.get("date") or ""))  # fmt: skip
    if kind.startswith("unknown_"):
        return card("warn", f"Unknown pawaPay {kind.removeprefix('unknown_')}",
                    f"pawaPay told us about a transaction we didn't start (status {d.get('status') or '-'}).",
                    str(d.get("id") or "")[:13])  # fmt: skip
    if kind in office.NOTICES:  # what the office was told on WhatsApp, word for word
        title, tone, _ = office.NOTICES[kind]
        text = str(d.get("text") or "")
        first = re.sub(r"^\W+", "", text.split("\n", 1)[0])  # the emoji the WhatsApp text opens with
        return card(tone, title, first[:220], order or str(d.get("rider") or ""),
                    [text] if "\n" in text or len(first) > 220 else [])  # fmt: skip
    # Anything new: the kind as a title and the data, briefly.
    summary = " · ".join(f"{k.replace('_', ' ')}: {v}" for k, v in d.items() if k != "text")
    return card("warn", kind.replace("_", " ").capitalize(), summary[:160], _phone(d),
                [d["text"]] if d.get("text") else [])  # fmt: skip


def href(a: AdminAlert) -> str:
    if a.order_id:
        return f"/admin/orders/{a.order_id}"
    if a.rider_id:
        return f"/admin/riders/{a.rider_id}"
    shop = (a.data or {}).get("merchant_id")
    return f"/admin/merchants/{shop}" if shop else ""


TONE_RANK = {"bad": 0, "warn": 1, "ok": 2}


def worst(alerts: list[AdminAlert]) -> Card | None:
    """For a list row: the most serious open alert (the newest of those), or None."""
    found = [_card(a) for a in alerts]
    return min(found, key=lambda c: (TONE_RANK.get(c.tone, 3), -c.at.timestamp())) if found else None


def one(a: AdminAlert) -> Card:
    """One alert as a card, not folded with others."""
    return _card(a)


def cards(alerts: list[AdminAlert]) -> list[Card]:
    """Newest first; the same kind about the same subject is folded into the newest card."""
    out: list[Card] = []
    seen: dict[tuple[str, str], Card] = {}
    for a in sorted(alerts, key=lambda x: (x.at, x.id), reverse=True):
        c = _card(a)
        key = (c.kind, c.subject)
        if c.subject and key in seen:
            first = seen[key]
            first.count += 1
            first.details.extend(c.details)
            first.ids.extend(c.ids)
            continue
        seen[key] = c
        out.append(c)
    return out
