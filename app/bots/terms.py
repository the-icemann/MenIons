"""What a shop and a rider agree to on WhatsApp before they give us anything: how it works, what
we keep and why, what we may do, what they agree to, how long we keep it, and their rights.

The same terms as the website (menions.com/terms, TERMS_URL) and the privacy notice (/privacy,
app/templates/privacy.html), and for riders the contract of employment they sign at the office.
When one changes, change the others, and PRIVACY_UPDATED (app/privacy.py).

Each is a plain text message (WhatsApp allows 4096 characters; a message with buttons only 1024),
followed by a short one with the *I agree* button.
"""

from __future__ import annotations

from app import merchants, plans, service_area
from app.config import get_settings
from app.privacy import checkin_when, privacy_link, terms_link


def _contact() -> str:
    phone = get_settings().company_phone
    return f"Call or message our office on {phone}, or write to us here." if phone else "Write to us here."


def shop_terms() -> str:
    s = get_settings()
    return (
        "📄 *Registering your shop with Menions*\n"
        "Please read this before you agree.\n\n"
        "*1. How it works*\n"
        "• You answer a few questions here: your shop's name, the owner's name, what you sell, about how many "
        "deliveries you send a day, your pickup location (shared while you're at the shop) and a landmark, "
        f"1 to {merchants.MAX_SAMPLE_PHOTOS} photos of what you sell, and the ID of the person who runs the shop: "
        "the owner, or someone who represents them.\n"
        "• Then you choose a plan, or take the free trial.\n"
        "• Our office checks every shop. Your plan or free trial starts only when your shop is approved. If we turn "
        "down a shop that has paid, we tell you why and refund the payment in full to the Mobile Money number it "
        "came from.\n"
        f"• For now we pick up and deliver only within {service_area.AREA_NAME}.\n\n"
        "*2. Plans and deliveries*\n"
        "• You pay for deliveries in advance with a plan. Each delivery uses one drop. Drops not used before your "
        "plan ends expire and are not refunded.\n"
        f"• The free trial: {plans.CATALOGUE[plans.TRIAL].drops} free drops to use within {plans.TRIAL_DAYS} days, "
        "once per shop.\n"
        "• A booking goes to a rider once your customer shares their location. The rider photographs the parcel at "
        "pickup and at delivery, and it's delivered only when your customer gives the rider the 4-digit delivery "
        "code.\n"
        "• You can cancel until the parcel is picked up, and the drop comes back. If a delivery fails, the parcel "
        "comes back to our office and our office reviews it: if approved, the drop comes back.\n\n"
        "*3. What we keep, and why*\n"
        "• Your shop's details and pickup pin: to run your account and send riders to you.\n"
        "• Your product photos: to check what you sell before your shop goes live.\n"
        "• The ID number and a photo of the ID of the owner or representative: to know who is behind each shop. "
        "Only our office sees it, and we give it to the police only if a delivery is linked to a crime.\n"
        "• For each booking: your customer's name and number (from you), the delivery location they share, the "
        "delivery code, and photos of the parcel at pickup and at delivery: to deliver it and settle disputes.\n"
        "• Your plan payments and receipts (reported to the Uganda Revenue Authority through EFRIS), and your TIN "
        "if you give it: to keep tax records.\n"
        "• The messages you send us here.\n\n"
        "*4. Who sees it*\n"
        "• Our office. The rider doing a delivery sees your pickup details and your customer's name, number and "
        "location. Your customer sees the progress of their parcel.\n"
        "• Services that carry it for us: WhatsApp (Meta) and our messaging provider, pawaPay and the mobile "
        "networks for payments, and the Uganda Revenue Authority for receipts. We never sell it.\n\n"
        "*5. What we may do*\n"
        "• Turn a shop down, or suspend one that gives false details, sends items we don't carry or misuses the "
        "service.\n"
        "• Refuse a parcel that looks unsafe or is badly packed.\n"
        "• Message you here about your shop, bookings, plan and receipts.\n"
        "• Change prices for future purchases. A plan you've paid for keeps its price and drops.\n\n"
        "*6. What you agree to*\n"
        "• Give true details, and keep your pickup location up to date.\n"
        "• Book only what you may lawfully sell, packed securely and described honestly. We don't carry anything "
        "illegal or dangerous: weapons, drugs, flammable or explosive items, live animals, or cash or valuables "
        "not agreed with us first.\n"
        "• Forward the delivery code message to your customer when you book, and tell us a customer agreed to our "
        "messages only if they did.\n\n"
        "*7. How long we keep it*\n"
        f"• Customers' locations, parcel photos and the messages we receive: deleted after {s.data_retention_days} "
        "days.\n"
        f"• A shop we turn down: its product photos and ID are deleted after {s.data_retention_days} days.\n"
        "• Receipts and payment records: kept for as long as tax law requires.\n\n"
        "*8. Your rights*\n"
        "You can ask what we hold about you, ask us to correct it, or ask us to delete it (except receipts and "
        f"payment records, which the law requires us to keep). {_contact()}\n\n"
        f"Full terms: {terms_link()}\nPrivacy notice: {privacy_link()}"
    )


def shop_terms_messages() -> list[str]:
    """The shop terms as WhatsApp messages: two, split before section 5, so each stays well under
    the 4096-character limit."""
    text = shop_terms()
    cut = text.index("\n\n*5. ")
    return [text[:cut], text[cut + 2 :]]


SHOP_AGREE = "Tap *I agree* to accept these terms and register your shop."


def rider_terms() -> str:
    s = get_settings()
    return (
        "🛵 *Ride with Menions*\n"
        "Please read this before you apply.\n\n"
        "*1. The job*\n"
        "• Menions riders are employed by Menions Hub. If you're approved, you sign a contract of employment at "
        "the office, starting with a 2-week probation. Your pay, leave and the rest are set out in it.\n"
        "• You deliver parcels for shops in Kampala on Menions electric bikes. There are no own motorbikes: you "
        "ride one of ours, check it over when you collect it, and hand it back at the end of your shift.\n"
        f"• We work Monday to Saturday, in rostered day ({s.shift_day_start_hour:02d}:00-{s.shift_change_hour:02d}:00) "
        f"or evening ({s.shift_change_hour:02d}:00-{s.shift_day_end_hour:02d}:00) shifts. The groups swap every "
        "two weeks.\n\n"
        "*2. What you need*\n"
        "• A valid driving permit, your National ID, an LC1 introduction letter, and a guarantor: someone who knows "
        "you well and vouches for you (not another rider).\n"
        "• Your own working smartphone with WhatsApp, data and enough charge for the whole shift. Jobs, check-ins "
        "and bike handovers all happen here.\n"
        "• To arrive on time for the shifts you're given, and to work them to the end.\n\n"
        "*3. What we ask for now*\n"
        "Your full name, driving permit number, National ID number (NIN), where you live, your guarantor's name "
        "and number, and photos of your permit, ID and LC1 letter and a selfie. The office checks them and calls "
        "your guarantor before your first shift, and may ask you to bring the originals.\n\n"
        "*4. What we record when you work*\n"
        "• Your shift times, when you arrive, the jobs you take, and photos of each parcel at pickup and at "
        "delivery.\n"
        "• Photos of the bike and its battery level at each handover.\n"
        f"• Your phone's location *only when you open a check-in link*: {checkin_when()}, never in the "
        "background.\n"
        "• Each bike's GPS tracker (from Spiro, who supply the bikes) records where the bike is at all times. We "
        "use it to protect the bikes and to check movements during a shift.\n"
        "• These records show the work you did, and are used to review it.\n\n"
        "*5. Who sees it*\n"
        "• Our office. Shops and customers see your name and number while you carry their parcel.\n"
        "• If one of our bikes isn't returned, we give your details, your guarantor's and your last check-in "
        "location to Spiro and the police.\n\n"
        "*6. How long we keep it, and your rights*\n"
        f"• Exact check-in locations: {s.checkin_exact_days} days, then rounded to about a kilometre.\n"
        f"• If we turn your application down, it and its photos are deleted after {s.data_retention_days} days.\n"
        "• You can ask what we hold about you, ask us to correct it, or ask us to delete it. "
        f"{_contact()}\n\n"
        f"Privacy notice: {privacy_link()}"
    )


RIDER_AGREE = "Tap *I agree* to accept these terms and start your application."


def rider_first_job(name: str) -> str:
    """Before the first shift of a rider who hasn't agreed to our terms yet (privacy_accepted_at
    unset): a rider the office added with /rider add. An applicant already agreed to rider_terms()
    when applying, and approving keeps that agreement. Sent with the *I agree* button, so at most
    1024 characters."""
    return (
        f"Welcome to Menions, {name}! 🛵\n\n"
        "Before your first shift, here is what we keep while you work:\n"
        "• Your name, phone number, driving permit, ID and the other details you gave us\n"
        "• Shift times, when you arrive, your jobs, and parcel photos at pickup and delivery\n"
        "• Bike photos and battery level at each handover\n"
        f"• Your phone's location only when you open a check-in link ({checkin_when()}), never in the "
        "background\n"
        "• The bike's GPS tracker, which records where the bike is at all times: we use it to protect the bike "
        "and check movements during a shift\n\n"
        "Shops and customers see your name and number while you carry their parcel. Your contract of employment "
        f"sets out the rest. Details: {privacy_link()}\n\nTap *I agree* to start."
    )
