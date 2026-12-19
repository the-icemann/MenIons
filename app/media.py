"""Repairing photos that were saved wrongly, or lost from the disk.

Before December 2026 the media download didn't follow Kapso's redirect, so some "photos" on disk
are the redirect's empty or HTML body, not an image, and the dashboard showed a blank page. Their
WhatsApp media ids were overwritten, but every webhook is kept (webhook_events), so the original
image message can be found again: by the sender's phone and the time the photo was saved, or for
a sign-up's photos, by their order. WhatsApp keeps media for about 30 days.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.messaging import MEDIA_REF, save_media
from app.models import WebhookEvent
from app.whatsapp.cloud_api import image_type

log = logging.getLogger(__name__)
NEAR = timedelta(minutes=2)


def file_type(path: str) -> str | None:
    """The image type of a saved file, or None if it's missing or not an image."""
    try:
        with open(path, "rb") as f:
            return image_type(f.read(16))
    except OSError:
        return None


def needs_repair(raw: str | None) -> bool:
    """A saved photo that is missing (its disk was replaced: a deploy without a volume) or isn't an
    image (an old download bug). Either way the original message can be downloaded again."""
    return bool(raw) and not raw.startswith((MEDIA_REF, "http:", "https:")) and file_type(raw) is None


def _images_from(session: Session, phone: str) -> list[tuple[datetime, str, str | None]]:
    """(received_at, media id, Kapso link) of every image message this phone sent, oldest first."""
    digits = phone.lstrip("+")
    rows = session.execute(
        select(WebhookEvent.received_at, WebhookEvent.raw)
        .where(WebhookEvent.kind == "message")
        .order_by(WebhookEvent.received_at, WebhookEvent.id)
    ).all()
    found = []
    for at, raw in rows:
        for msg in _messages(raw):
            sender = str(msg.get("from") or (raw.get("conversation") or {}).get("phone_number") or "").lstrip("+")
            image = msg.get("image") if msg.get("type") == "image" else None
            if sender == digits and isinstance(image, dict) and image.get("id"):
                kapso = msg.get("kapso") or {}
                found.append((at, image["id"], kapso.get("media_url") or (kapso.get("media_data") or {}).get("url")))
    return found


def _messages(raw) -> list[dict]:
    if not isinstance(raw, dict):
        return []
    if isinstance(raw.get("message"), dict):  # Kapso's format
        return [raw["message"]]
    out = []  # Meta's format
    for entry in raw.get("entry") or []:
        for change in entry.get("changes") or []:
            out += (change.get("value") or {}).get("messages") or []
    return [m for m in out if isinstance(m, dict)]


def _download(found: tuple[datetime, str, str | None], name: str) -> str | None:
    saved = save_media(found[1], name, found[2])
    return saved if not saved.startswith(MEDIA_REF) else None


def repair_near(session: Session, phone: str, at: datetime, name: str) -> str | None:
    """The image this phone sent closest to `at` (within NEAR), downloaded again; None if not found."""
    images = [i for i in _images_from(session, phone) if abs(i[0] - at) <= NEAR]
    if not images:
        return None
    return _download(min(images, key=lambda i: abs(i[0] - at)), name)


def repair_in_order(session: Session, phone: str, before: datetime, count: int, index: int, name: str) -> str | None:
    """Photos sent as a series (a sign-up's): the index-th of the last `count` images sent before
    `before`, downloaded again; None if not found."""
    images = [i for i in _images_from(session, phone) if i[0] <= before][-count:]
    if len(images) != count:
        log.warning("photo repair: expected %d images from the phone, found %d", count, len(images))
        return None
    return _download(images[index], name)
