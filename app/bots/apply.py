"""Applying to ride with Menions, on WhatsApp: privacy notice, name, permit, NIN, plate (only
while own bikes are allowed, OWN_BIKES_ALLOWED; otherwise every rider rides a company bike), photos of the permit and ID and a selfie, then submit. The office
reviews it (a link to app/riders.py's review page) and approves with /rider approve.

Reached from the welcome a new number gets (app/bots/merchant.py handle_unknown).
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from app import riders, shifts
from app.bots.common import box, choice_of, clear, ctx, go, is_reset, local_phone, step_of, text_of
from app.config import get_settings
from app.events import InboundEvent, MediaReceived
from app.messaging import save_media
from app.models import Conversation
from app.phones import InvalidPhone, normalize_phone
from app.privacy import discard_context_files, privacy_link

KEYWORDS = frozenset({"rider", "ride", "apply", "boda", "job", "jobs", "work"})
PHOTO_STEPS = {
    "app:photo_permit": ("permit", "app:photo_id", "📷 Now a clear photo of the *front of your National ID*."),
    "app:photo_id": ("id", "app:photo_selfie", "📷 Now a *selfie*: your face clearly, no sunglasses or helmet."),
    "app:photo_selfie": (
        "selfie",
        "app:photo_lc1",
        "📷 Last one: a photo of your *LC1 introduction letter* (from the LC1 chairperson where you live).",
    ),
    "app:photo_lc1": ("lc1", "app:confirm", ""),
}


def welcome(phone: str) -> str:
    return (
        "Ride with Menions 🛵\n\n"
        "We'll ask for your name, driving permit, National ID, where you live, a guarantor, photos of your "
        "permit, ID and LC1 letter, and a selfie. "
        "The office checks them before your first shift.\n\n"
        "We keep these details and photos to check who you are, and call your guarantor. If one of our bikes "
        "isn't returned, we give them to Spiro and the police. When you're on shift we also keep your shift times, "
        "your jobs, photos of the bike you hand back, and your location *each time you open a check-in link* "
        f"(never in the background). Details: {privacy_link()}\n\nTap *I agree* to start."
    )


def wants_to_apply(session: Session, event: InboundEvent, conversation: Conversation) -> bool:
    """Is this message for the application flow? (Also: anyone with an application waiting.)"""
    if choice_of(event).startswith("app:") or step_of(conversation, "app:"):
        return True
    if choice_of(event).startswith("onb:"):
        return False
    if riders.open_application(session, conversation.phone) is not None:
        return True
    welcome_or_nothing = conversation.step in (None, "", "onb:welcome")
    return welcome_or_nothing and text_of(event).lower().strip(" !.") in KEYWORDS


def _summary(c: dict) -> str:
    return (
        "Please check:\n"
        f"Name: {c['name']}\nDriving permit: {c['permit']}\nNIN: {c['nin']}\n"
        + (f"Number plate: {c.get('plate') or 'no own bike'}\n" if get_settings().own_bikes_allowed else "")
        + f"Lives in: {c['home_area']}\n"
        f"Guarantor: {c['guarantor_name']}, {local_phone(c['guarantor_phone'])}\n"
        "Photos: permit ✅ ID ✅ selfie ✅ LC1 letter ✅"
    )


def handle(session: Session, event: InboundEvent, conversation: Conversation) -> None:
    phone, out = conversation.phone, box(session)
    choice, text = choice_of(event), text_of(event)

    pending = riders.open_application(session, phone)
    if pending is not None:
        clear(conversation)
        out.text(phone, "Your rider application is with the office. We'll message you here once it's checked. 🙏")
        return
    if choice == "app:no":
        discard_context_files(conversation)
        clear(conversation)
        out.text(phone, "No problem. Send *rider* any time you'd like to apply.")
        return
    if choice in ("app:apply", "app:restart") or not step_of(conversation, "app:") or is_reset(event):
        discard_context_files(conversation)  # photos from an unfinished application
        clear(conversation)
        go(conversation, "app:agree")
        out.buttons(phone, welcome(phone), [("app:agree", "I agree"), ("app:no", "Not now")])
        return

    step, c = conversation.step, ctx(conversation)
    if step == "app:agree":
        if choice != "app:agree":
            out.buttons(
                phone, "Tap *I agree* to start your application.", [("app:agree", "I agree"), ("app:no", "Not now")]
            )
            return
        go(conversation, "app:name", privacy_at=event.received_at.isoformat(), photos={})
        out.text(phone, "What's your *full name*, as it is on your National ID?")
    elif step == "app:name":
        if not 3 <= len(text) <= 80 or " " not in text.strip():
            out.text(phone, "Please type your full name (first and last name).")
            return
        go(conversation, "app:permit", name=" ".join(text.split()))
        out.text(phone, "Your *driving permit number*?")
    elif step == "app:permit":
        permit = riders.clean(text)
        if not riders.PERMIT.match(permit):
            out.text(phone, "That doesn't look like a driving permit number. Type it as it is on the permit.")
            return
        go(conversation, "app:nin", permit=permit)
        out.text(phone, "Your *National ID number* (NIN: 14 letters and digits, e.g. CM90001234ABCD)?")
    elif step == "app:nin":
        nin = riders.clean(text)
        if not riders.NIN.match(nin):
            out.text(phone, "A NIN has 14 letters and digits, like CM90001234ABCD. Please type it again.")
            return
        if not get_settings().own_bikes_allowed:  # everyone rides one of our bikes
            go(conversation, "app:home", nin=nin, plate=None)
            out.text(phone, "Where do you *live*? Your village or zone and parish, like: Kisugu zone, Makindye.")
            return
        go(conversation, "app:plate", nin=nin)
        out.buttons(
            phone,
            "Do you have your *own motorbike*? Type its number plate (like UFA123B).\n\n"
            "No bike? Tap *No own bike*: you'll ride one of ours.",
            [("app:noplate", "No own bike")],
        )
    elif step == "app:plate":
        plate = None
        if choice != "app:noplate":
            plate = riders.clean(text)
            if not riders.PLATE.match(plate):
                out.buttons(phone, "A Ugandan plate starts with U, like UFA123B. Type it again, or:",
                            [("app:noplate", "No own bike")])  # fmt: skip
                return
        go(conversation, "app:home", plate=plate)
        out.text(phone, "Where do you *live*? Your village or zone and parish, like: Kisugu zone, Makindye.")
    elif step == "app:home":
        if not 3 <= len(text) <= 120:
            out.text(phone, "Please type where you live: village or zone, and parish.")
            return
        go(conversation, "app:g_name", home_area=" ".join(text.split()))
        out.text(
            phone,
            "Your *guarantor*: someone who knows you well and vouches for you, like a relative or employer "
            "(not another rider). The office will call them.\n\nTheir *full name*?",
        )
    elif step == "app:g_name":
        if not 3 <= len(text) <= 80 or " " not in text.strip():
            out.text(phone, "Please type your guarantor's full name (first and last name).")
            return
        go(conversation, "app:g_phone", guarantor_name=" ".join(text.split()))
        out.text(phone, "Your guarantor's *phone number*?")
    elif step == "app:g_phone":
        try:
            g_phone = normalize_phone(text)
        except InvalidPhone:
            out.text(phone, "That isn't a Ugandan mobile number. Type it like 0772123456.")
            return
        if g_phone == phone:
            out.text(phone, "Your guarantor must be someone else. Please type *their* number.")
            return
        go(conversation, "app:photo_permit", guarantor_phone=g_phone)
        out.text(phone, "📷 Now send a clear photo of your *driving permit* (📎 → Camera).")
    elif step in PHOTO_STEPS:
        kind, next_step, prompt = PHOTO_STEPS[step]
        if not (isinstance(event, MediaReceived) and event.kind == "image"):
            out.text(phone, f"Please send a *photo* of your {riders.PHOTO_KINDS[kind].lower()} (📎 → Camera).")
            return
        digits = phone.lstrip("+")
        path = save_media(event.media_id, f"apply-{digits}-{kind}-{event.provider_message_id or ''}"[:120], event.media_url)
        go(conversation, next_step, photos={**c.get("photos", {}), kind: path})
        if next_step == "app:confirm":
            out.buttons(phone, _summary(ctx(conversation)), [("app:submit", "Submit"), ("app:restart", "Start again")])
        else:
            out.text(phone, prompt)
    elif step == "app:confirm":
        if choice != "app:submit":
            out.buttons(phone, _summary(c), [("app:submit", "Submit"), ("app:restart", "Start again")])
            return
        application = riders.submit(session, phone, c, event.received_at)
        clear(conversation)
        out.text(
            phone,
            "✅ Application sent. The office will check your documents and message you here. "
            "You may be asked to bring the originals.",
        )
        shifts.notify_admins(
            session,
            f"🛵 New rider application: {application.name}, {local_phone(phone)}, "
            f"plate {application.plate or 'none (company bike)'}, guarantor {application.guarantor_name} "
            f"{local_phone(application.guarantor_phone)}.\nReview: {riders.review_link(application)}\n"
            f"Then /rider approve {local_phone(phone).replace(' ', '')} or /rider reject {local_phone(phone).replace(' ', '')} reason",
        )
    else:
        clear(conversation)
        out.buttons(phone, welcome(phone), [("app:agree", "I agree"), ("app:no", "Not now")])
        go(conversation, "app:agree")
