"""The WhatsApp templates for messages outside the 24-hour window.

WhatsApp only lets us start a conversation with wording Meta approved beforehand. Each template
here is about one thing that happened on an order, plan, shift or account, with no selling in it,
so that Meta files it as UTILITY: marketing templates cost more, people can opt out of them, and
Meta may hold them back.

A template is used only once its name is in WHATSAPP_TEMPLATES (add it when Meta has approved it).
Until then the message goes through WHATSAPP_UPDATE_TEMPLATE. The wording here must be the same as
the wording Meta approved: to change it, submit it again first.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Template:
    name: str
    body: str
    examples: tuple[str, ...]  # one per {{n}}; Meta's reviewer reads the message with these
    quick_replies: tuple[str, ...] = ()  # WhatsApp sends back the text of the one tapped

    def definition(self, language: str = "en") -> dict:
        """What is submitted to Meta for approval."""
        components: list[dict] = [
            {"type": "BODY", "text": self.body, "example": {"body_text": [list(self.examples)]}}
        ]
        if self.quick_replies:
            buttons = [{"type": "QUICK_REPLY", "text": label} for label in self.quick_replies]
            components.append({"type": "BUTTONS", "buttons": buttons})
        return {
            "name": self.name,
            "language": language,
            "category": "UTILITY",
            "parameter_format": "POSITIONAL",
            "components": components,
        }


# customer, shop, order code, privacy notice link. The button's reply opens the 24-hour window,
# and the customer bot answers it with WhatsApp's own "Send location" button.
DELIVERY_LOCATION = Template(
    "menions_delivery_location",
    "Hello {{1}}, {{2}} has booked a Menions delivery to you. Your order number is {{3}}.\n\n"
    "Our rider needs your location to bring the parcel. Tap the button below to share it.\n\n"
    "We use your number and location only for this delivery. Privacy notice: {{4}} (Menions, Kampala)",
    ("Sarah", "Grace's Boutique", "MNI-1042", "https://api.menions.com/privacy"),
    quick_replies=("Share my location",),
)

# order code, shop, rider, rider's phone. Not the delivery code: Meta refused a version with it
# (INCORRECT_CATEGORY; it files codes as authentication). The customer got it when they shared
# their location, and the button makes the customer bot send it again.
PARCEL_ON_THE_WAY = Template(
    "menions_parcel_picked_up",
    "Your Menions order {{1}} from {{2}} has been picked up and is on the way to you.\n\n"
    "Rider: {{3}}\n"
    "Phone: {{4}}\n\n"
    "Tap the button below to see your order details before the rider arrives.",
    ("MNI-1042", "Grace's Boutique", "John Okello", "0772 123456"),
    quick_replies=("See my order",),
)

# order code, "from <shop>" (to the customer) or "for <customer>" (to the shop)
ORDER_CANCELLED = Template(
    "menions_order_cancelled",
    "Your Menions order {{1}} {{2}} has been cancelled. No rider will deliver this order.",
    ("MNI-1042", "from Grace's Boutique"),
)

# kind of receipt, its number, what it is for, link
RECEIPT = Template(
    "menions_receipt",
    "Your Menions document is ready.\n\n"
    "Type: {{1}}\n"
    "Number: {{2}}\n"
    "For: {{3}}\n"
    "View it here: {{4}}\n\n"
    "Keep this link private: anyone who has it can open the document.",
    ("Plan purchase receipt", "PLN-000123", "Weekly Gold", "https://api.menions.com/r/PLN-000123?k=abc123"),
)

# plan, drops left, "until <date>" or "with no expiry"
PLAN_BALANCE = Template(
    "menions_plan_balance",
    "Your Menions {{1}} plan balance:\n\n"
    "Deliveries left: {{2}}\n"
    "Valid: {{3}}\n\n"
    "Reply to this message to see your plan details.",
    ("Weekly Gold", "3", "until Fri 18 Dec 14:00"),
)

# plan, when it ended
PLAN_ENDED = Template(
    "menions_plan_ended",
    "Your Menions {{1}} plan ended on {{2}}. New deliveries can't be booked on this plan.\n\n"
    "Reply to this message to see your account.",
    ("Weekly Gold", "Fri 18 Dec 14:00"),
)

# shop, plan
SHOP_APPROVED = Template(
    "menions_shop_approved",
    "Your Menions account for {{1}} has been approved, and the {{2}} plan you paid for is now active.\n\n"
    "Reply to this message to open your menu and book a delivery.",
    ("Grace's Boutique", "Weekly Gold"),
)

# kind of shift, its hours, bike, latest collection time. Sent an hour before the shift, and again
# before the collection deadline. The rider bot starts the shift on the first button only.
SHIFT_TODAY = Template(
    "menions_shift_today",
    "Your Menions {{1}} shift today is {{2}}.\n\n"
    "Bike: {{3}}\n"
    "Collect it by: {{4}}\n\n"
    "Tap the first button when you arrive at the office to start your shift. If you can't work today, tap the "
    "second button so the office knows.",
    ("day", "07:00-14:00", "EV-01 (UFA123B)", "08:30"),
    quick_replies=("I'm at the office", "I can't come"),
)

ALL = (
    DELIVERY_LOCATION,
    PARCEL_ON_THE_WAY,
    ORDER_CANCELLED,
    RECEIPT,
    PLAN_BALANCE,
    PLAN_ENDED,
    SHOP_APPROVED,
    SHIFT_TODAY,
)
