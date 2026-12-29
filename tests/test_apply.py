"""Applying to ride on WhatsApp, and the office approving or turning it down."""

import itertools
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from app import messaging, privacy, router
from app.config import get_settings
from app.events import ButtonReply, MediaReceived, TextMessage
from app.messaging import take_outbox
from app.models import ApplicationStatus, Rider, RiderApplication, Role
from app.whatsapp.fake import FakeProvider
from tests.conftest import T0, phone

ADMIN = "+256799999001"
_ids = itertools.count(1)
_clock = itertools.count(1)


@pytest.fixture(autouse=True)
def fake_provider():
    provider = FakeProvider()
    messaging.set_provider(provider)
    yield provider
    messaging.set_provider(None)


def _send(session, event):
    take_outbox(session)
    with session.begin_nested():
        router.dispatch(session, event)
    return take_outbox(session)


def _base(sender):
    return {"provider_message_id": f"wamid.AP{next(_ids)}", "received_at": T0 + timedelta(seconds=next(_clock)),
            "phone": sender}  # fmt: skip


def say(session, sender, words):
    return _send(session, TextMessage(text=words, **_base(sender)))


def tap(session, sender, button_id):
    return _send(session, ButtonReply(button_id=button_id, title="", **_base(sender)))


def photo(session, sender, provider, data=b"\xff\xd8jpeg"):
    media_id = f"media{next(_ids)}"
    provider.media[media_id] = data
    return _send(session, MediaReceived(kind="image", media_id=media_id, **_base(sender)))


def body(out, who=None):
    return "\n".join(m.body for m in out if who is None or m.phone == who)


def buttons(out, who):
    return [b for m in out if m.phone == who for b in m.buttons]


def apply_fully(session, applicant, provider):
    tap(session, applicant, "app:apply")
    tap(session, applicant, "app:agree")
    say(session, applicant, "Musa Kato")
    say(session, applicant, "DL1234567")
    say(session, applicant, "cm90001234abcd")
    say(session, applicant, "Kisugu zone, Makindye")
    say(session, applicant, "Nakato Sarah")
    say(session, applicant, "0701 234567")
    for _ in range(3):
        photo(session, applicant, provider)
    out = photo(session, applicant, provider)
    assert ("app:submit", "Submit") in buttons(out, applicant)
    return tap(session, applicant, "app:submit")


def test_the_welcome_offers_to_ride(session):
    out = say(session, phone(), "Hello")
    assert ("app:apply", "Ride with us") in [b for m in out for b in m.buttons]


def test_applying_from_first_message_to_approval(session, fake_provider):
    applicant = phone()
    out = say(session, applicant, "rider")  # the keyword works too
    assert "never in the background" in body(out) and ("app:agree", "I agree") in buttons(out, applicant)
    terms = body(out)  # in full before they agree: the job, what they need, what's recorded
    assert "contract of employment" in terms and "smartphone with WhatsApp" in terms
    assert "GPS tracker" in terms and "at all times" in terms and "no own motorbikes" in terms
    tap(session, applicant, "app:agree")
    assert "first and last" in body(say(session, applicant, "Musa"))
    say(session, applicant, "Musa  Kato")
    assert "doesn't look like" in body(say(session, applicant, "x"))
    say(session, applicant, "dl1234567")
    assert "14 letters" in body(say(session, applicant, "123"))
    out = say(session, applicant, "CM90001234ABCD")
    assert "Where do you *live*" in body(out)  # no number plate: riders work on our bikes only
    say(session, applicant, "Kisugu zone,   Makindye")
    assert "first and last" in body(say(session, applicant, "Sarah"))
    say(session, applicant, "Nakato Sarah")
    assert "isn't a Ugandan mobile" in body(say(session, applicant, "12345"))
    assert "someone else" in body(say(session, applicant, applicant))
    out = say(session, applicant, "0701234567")
    assert "driving permit" in body(out)
    assert "Please send a *photo*" in body(say(session, applicant, "here"))
    photo(session, applicant, fake_provider)
    photo(session, applicant, fake_provider)
    assert "LC1 introduction letter" in body(photo(session, applicant, fake_provider))
    out = photo(session, applicant, fake_provider)
    assert "plate" not in body(out).lower() and "Guarantor: Nakato Sarah, 0701 234567" in body(out)
    assert "LC1 letter ✅" in body(out)
    out = tap(session, applicant, "app:submit")
    assert "Application sent" in body(out, applicant)
    admin_text = body(out, ADMIN)
    assert "New rider application: Musa Kato" in admin_text and "https://menions.test/a/" in admin_text

    application = session.execute(select(RiderApplication).where(RiderApplication.phone == applicant)).scalar_one()
    assert application.status == ApplicationStatus.SUBMITTED
    assert (application.permit_number, application.national_id) == ("DL1234567", "CM90001234ABCD")
    assert set(application.photos) == {"permit", "id", "selfie", "lc1"}
    assert (application.home_area, application.guarantor_phone) == ("Kisugu zone, Makindye", "+256701234567")
    assert all(Path(p).is_file() for p in application.photos.values())
    assert router.resolve_role(session, applicant) == Role.UNKNOWN
    assert "with the office" in body(say(session, applicant, "hi"))

    assert "Musa Kato" in body(say(session, ADMIN, "/applications"))
    out = say(session, ADMIN, f"/rider approve {applicant}")
    assert "approved as a rider" in body(out, ADMIN) and "tap *I'm at the office*" in body(out, applicant)
    rider = session.execute(select(Rider).where(Rider.phone == applicant)).scalar_one()
    assert rider.documents_checked_by == ADMIN and rider.privacy_accepted_at == application.privacy_accepted_at
    assert rider.national_id == "CM90001234ABCD" and application.status == ApplicationStatus.APPROVED
    assert (rider.guarantor_name, rider.home_area) == ("Nakato Sarah", "Kisugu zone, Makindye")
    # One copy: approving moved the details to the rider, and the application keeps none of them.
    assert rider.permit_number == "DL1234567" and rider.guarantor_phone == "+256701234567"
    assert application.permit_number is application.national_id is application.home_area is None
    assert application.guarantor_name is application.guarantor_phone is None
    assert application.name == "Musa Kato" and set(application.photos) == {"permit", "id", "selfie", "lc1"}
    assert router.resolve_role(session, applicant) == Role.RIDER
    assert "no application waiting" in body(say(session, ADMIN, f"/rider approve {applicant}"))


def test_turning_an_application_down(session, fake_provider):
    applicant = phone()
    apply_fully(session, applicant, fake_provider)
    assert "give a reason" in body(say(session, ADMIN, f"/rider reject {applicant}"))
    out = say(session, ADMIN, f'/rider reject {applicant} "permit expired"')
    assert "permit expired" in body(out, applicant)
    application = session.execute(select(RiderApplication).where(RiderApplication.phone == applicant)).scalar_one()
    assert application.status == ApplicationStatus.REJECTED
    # They can apply again, and the turned-down one is cleaned up later.
    assert ("app:agree", "I agree") in buttons(say(session, applicant, "rider"), applicant)
    files = list(application.photos.values())
    days = get_settings().data_retention_days
    assert privacy.purge_old_data(session, application.decided_at + timedelta(days=days + 1))["applications"] == 1
    assert application.name == "(removed)" and application.photos == {} and not any(Path(p).exists() for p in files)
    assert application.guarantor_phone is None and application.home_area is None


def test_the_review_page_needs_the_token(session, client, fake_provider):
    applicant = phone()
    apply_fully(session, applicant, fake_provider)
    application = session.execute(select(RiderApplication).where(RiderApplication.phone == applicant)).scalar_one()
    page = client.get(f"/a/{application.id}?k={application.review_token}")
    assert page.status_code == 200 and "Musa Kato" in page.text and "CM90001234ABCD" in page.text
    assert "plate" not in page.text.lower()
    assert "Nakato Sarah" in page.text and "LC1 letter" in page.text
    assert f"/rider approve {applicant}" in page.text
    photo_page = client.get(f"/a/{application.id}/photo/selfie?k={application.review_token}")
    assert photo_page.status_code == 200 and photo_page.content == b"\xff\xd8jpeg"
    assert client.get(f"/a/{application.id}?k=wrong").status_code == 404
    assert client.get(f"/a/{application.id}/photo/selfie").status_code == 404
    assert client.get(f"/a/{application.id}/photo/other?k={application.review_token}").status_code == 404


def test_forgetting_an_applicant(session, fake_provider):
    applicant = phone()
    apply_fully(session, applicant, fake_provider)
    assert "Rider applications (with ID photos): 1" in privacy.describe(session, applicant)
    result = privacy.forget(session, applicant, T0 + timedelta(days=1))
    assert "1 rider application(s)" in result
    application = session.execute(select(RiderApplication)).scalars().all()[-1]
    assert application.status == ApplicationStatus.REJECTED and application.national_id is None


def test_ride_with_us_works_straight_from_the_welcome(session):
    newcomer = phone()
    say(session, newcomer, "Hello")
    out = tap(session, newcomer, "app:apply")
    assert ("app:agree", "I agree") in buttons(out, newcomer)
    other = phone()
    say(session, other, "Hello")
    assert ("app:agree", "I agree") in buttons(say(session, other, "rider"), other)


def test_photos_of_an_unfinished_application_are_deleted(session, fake_provider):
    applicant = phone()
    tap(session, applicant, "app:apply")
    tap(session, applicant, "app:agree")
    for words in ("Musa Kato", "DL1234567", "CM90001234ABCD", "Kisugu", "Nakato Sarah", "0701234567"):
        say(session, applicant, words)
    photo(session, applicant, fake_provider)
    photo(session, applicant, fake_provider)
    from app.models import Conversation

    files = list(session.get(Conversation, applicant).context["photos"].values())
    assert len(files) == 2 and all(Path(p).is_file() for p in files)
    tap(session, applicant, "app:restart")
    assert not any(Path(p).exists() for p in files)
    # Abandoned: removed by the clean-up; deleted on request: removed by /forget.
    for cleanup in ("purge", "forget"):
        who = phone()
        tap(session, who, "app:apply")
        tap(session, who, "app:agree")
        for words in ("Musa Kato", "DL1234567", "CM90001234ABCD", "Kisugu", "Nakato Sarah", "0701234567"):
            say(session, who, words)
        photo(session, who, fake_provider)
        files = list(session.get(Conversation, who).context["photos"].values())
        if cleanup == "purge":
            session.get(Conversation, who).updated_at = T0 - timedelta(days=200)
            session.flush()
            privacy.purge_old_data(session, T0)
        else:
            privacy.forget(session, who, T0)
        assert not any(Path(p).exists() for p in files)
