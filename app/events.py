"""Normalized inbound events. Everything past the adapter works with these, never with a
provider's raw payload."""

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True, kw_only=True)
class InboundEvent:
    provider_message_id: str | None
    received_at: datetime


@dataclass(frozen=True, kw_only=True)
class TextMessage(InboundEvent):
    phone: str
    text: str


@dataclass(frozen=True, kw_only=True)
class ButtonReply(InboundEvent):
    phone: str
    button_id: str
    title: str


@dataclass(frozen=True, kw_only=True)
class ListReply(InboundEvent):
    phone: str
    row_id: str
    title: str


@dataclass(frozen=True, kw_only=True)
class FlowSubmit(InboundEvent):
    phone: str
    flow_token: str | None
    fields: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class LocationShared(InboundEvent):
    phone: str
    lat: float
    lng: float
    name: str | None = None
    address: str | None = None


@dataclass(frozen=True, kw_only=True)
class ContactShared(InboundEvent):
    """A contact card sent from the phone's address book (📎 → Contact)."""

    phone: str
    contacts: list[tuple[str, list[str]]]  # (name, [phone numbers as given])


@dataclass(frozen=True, kw_only=True)
class MediaReceived(InboundEvent):
    phone: str
    kind: str  # image | video | audio | document | sticker
    media_id: str
    caption: str | None = None
    media_url: str | None = None  # Kapso's download link (message.kapso.media_url), when it gives one


@dataclass(frozen=True, kw_only=True)
class StatusUpdate(InboundEvent):
    """Delivery status of a message we sent. provider_message_id equals message_id."""

    message_id: str
    status: str  # sent | delivered | read | failed
    error: dict[str, Any] | None = None


@dataclass(frozen=True, kw_only=True)
class UnknownEvent(InboundEvent):
    raw: Any
    reason: str = ""  # set when the item was understood but deliberately not acted on


# A forwarded location arrives as text: "‎Location: https://maps.google.com/?q=0.3127,32.5815".
# Also accepted: other Google Maps links with coordinates, and bare "0.3127, 32.5815".
_NUM = r"(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)"
_LOCATION_TEXT = re.compile(
    r"^\W*(?:location\s*:\s*)?"
    r"(?:https?://(?:www\.)?(?:maps\.google\.[a-z.]+/\S*?[?&](?:q|ll|query)=|google\.[a-z.]+/maps\S*?[@/=])"
    + _NUM
    + r"\S*|"
    + _NUM
    + r")\s*$",
    re.IGNORECASE,
)


def as_location(event: InboundEvent) -> InboundEvent:
    """A text that is only a location (a forwarded pin or a maps link) becomes a LocationShared.
    Anything else is returned unchanged."""
    if not isinstance(event, TextMessage):
        return event
    found = _LOCATION_TEXT.match(event.text.strip().lstrip("\u200e\u200f"))
    if not found:
        return event
    lat, lng = (float(v) for v in (found.group(1, 2) if found.group(1) else found.group(3, 4)))
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return event
    return LocationShared(
        provider_message_id=event.provider_message_id,
        received_at=event.received_at,
        phone=event.phone,
        lat=lat,
        lng=lng,
    )
