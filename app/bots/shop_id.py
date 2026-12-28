"""The ID of the person behind a shop: its owner, or the representative who registers it.

Asked at registration (app/bots/merchant.py, steps "onb:id_*") and, for shops that registered
before it was asked, from the menu (*ID details*, steps "id:*"). The same questions either way:
owner or representative (and then the representative's name), the kind of ID, its number, a
photo of it. Kept on the shop (merchants.id_*) so the office knows who is behind every shop, and
can give it to the police if a delivery is linked to a crime.
"""

from __future__ import annotations

import re
from datetime import datetime

from sqlalchemy.orm import Session

from app.bots.common import box, choice_of, ctx, go, text_of
from app.events import InboundEvent, MediaReceived
from app.messaging import save_media
from app.models import Conversation, Merchant

NIN = re.compile(r"^[A-Z0-9]{14}$")  # as riders.NIN
OTHER_ID = re.compile(r"^[A-Z0-9-]{5,20}$")  # passport, refugee ID, foreign national ID
ID_TYPES = {"nin": "National ID", "other": "Passport or other ID"}
ROLES = {"owner": "Owner", "representative": "Representative"}

WHY = (
    "🪪 *Who is behind the shop?* To keep Menions safe for shops, riders and customers, we keep the ID of the "
    "person who runs each shop on Menions: the owner, or someone who represents them. Only our office sees it. "
    "We give it to the police only if a delivery is linked to a crime."
)


def _clean(raw: str) -> str:
    return re.sub(r"\s", "", raw).upper()


def start(session: Session, conversation: Conversation, prefix: str, intro: str = WHY) -> None:
    go(conversation, f"{prefix}who")
    box(session).buttons(
        conversation.phone,
        f"{intro}\n\nAre you the *owner* of the shop?",
        [(f"{prefix}owner", "I'm the owner"), (f"{prefix}rep", "I represent them")],
    )


def _ask_type(session: Session, conversation: Conversation, prefix: str) -> None:
    go(conversation, f"{prefix}type")
    box(session).buttons(
        conversation.phone,
        "Which ID do you have?",
        [(f"{prefix}nin", "National ID"), (f"{prefix}other", "Passport / other")],
    )


def step(session: Session, event: InboundEvent, conversation: Conversation, prefix: str) -> bool:
    """One answer. True once all is in the conversation's context (id_* keys) and the caller
    takes over; False while a question is still open."""
    phone, out = conversation.phone, box(session)
    choice, text = choice_of(event), text_of(event)
    where = (conversation.step or "").removeprefix(prefix)
    c = ctx(conversation)

    if where == "who":
        if choice == f"{prefix}owner":
            go(conversation, None, id_role="owner", id_name=None)
            _ask_type(session, conversation, prefix)
        elif choice == f"{prefix}rep":
            go(conversation, f"{prefix}name", id_role="representative")
            out.text(phone, "Your *full name*, as it is on your ID?")
        else:
            start(session, conversation, prefix, "Please tap one:")
        return False
    if where == "name":
        if not 2 <= len(text) <= 80:
            out.text(phone, "Please type your full name, as it is on your ID.")
            return False
        go(conversation, None, id_name=" ".join(text.split()))
        _ask_type(session, conversation, prefix)
        return False
    if where == "type":
        kind = choice.removeprefix(prefix) if choice.startswith(prefix) else ""
        if kind not in ID_TYPES:
            _ask_type(session, conversation, prefix)
            return False
        go(conversation, f"{prefix}number", id_type=kind)
        out.text(
            phone,
            "Your *NIN* (14 letters and digits, on the front of the National ID, e.g. CM90001234ABCD)?"
            if kind == "nin"
            else "The *ID number*, as it is on your passport or ID?",
        )
        return False
    if where == "number":
        number = _clean(text)
        if not (NIN if c.get("id_type") == "nin" else OTHER_ID).match(number):
            out.text(
                phone,
                "A NIN has 14 letters and digits, like CM90001234ABCD. Please type it again."
                if c.get("id_type") == "nin"
                else "That doesn't look like an ID number. Type it as it is on the ID (letters and digits).",
            )
            return False
        go(conversation, f"{prefix}photo", id_number=number)
        page = "the *front of your National ID*" if c.get("id_type") == "nin" else "the *photo page of your ID*"
        out.text(phone, f"📷 Now a clear photo of {page}, with every word readable (📎 → Camera).")
        return False
    if where == "photo":
        if not (isinstance(event, MediaReceived) and event.kind == "image"):
            out.text(phone, "Please send a *photo* of your ID (📎 → Camera).")
            return False
        digits = phone.lstrip("+")
        path = save_media(event.media_id, f"shop-{digits}-id-{event.provider_message_id or ''}"[:120], event.media_url)
        go(conversation, None, id_photo=path)
        return True
    start(session, conversation, prefix)
    return False


def summary(c: dict, owner_name: str) -> str:
    """The lines of the registration summary."""
    holder = owner_name if c.get("id_role") == "owner" else c.get("id_name")
    return (
        f"ID: {holder} ({ROLES.get(c.get('id_role'), '-').lower()}), "
        f"{ID_TYPES.get(c.get('id_type'), '-')} {c.get('id_number')} ✅ photo"
    )


def save(merchant: Merchant, c: dict, at: datetime) -> None:
    merchant.id_role = c["id_role"]
    merchant.id_name = merchant.owner_name if c["id_role"] == "owner" else c["id_name"]
    merchant.id_type, merchant.id_number, merchant.id_photo = c["id_type"], c["id_number"], c["id_photo"]
    merchant.id_given_at = at


def missing(merchant: Merchant) -> bool:
    return merchant.id_number is None
