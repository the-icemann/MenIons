"""The ID of the person behind a shop: asked at registration, and from shops from before."""

from app import privacy
from app.bots import shop_id
from app.models import MerchantStatus
from tests.conftest import T0, make_merchant
from tests.test_bots import ADMIN, body, buttons, photo, rows, say, tap


def test_a_shop_from_before_is_asked_from_the_menu_but_can_still_book(session):
    merchant = make_merchant(session, id_number=None)
    out = say(session, merchant.phone, "menu")
    assert "We need the ID" in body(out, merchant.phone) and "m:id" in rows(out, merchant.phone)
    assert "Who is it for?" in body(tap(session, merchant.phone, "m:book"), merchant.phone)  # not blocked

    assert "Who is behind the shop?" in body(tap(session, merchant.phone, "m:id"), merchant.phone)
    tap(session, merchant.phone, "id:owner")
    tap(session, merchant.phone, "id:other")
    assert "photo page" in body(say(session, merchant.phone, "B1234567"), merchant.phone)
    out = photo(session, merchant.phone)
    assert "your ID is saved" in body(out, merchant.phone) and "We need the ID" not in body(out, merchant.phone)
    assert (merchant.id_role, merchant.id_name, merchant.id_type, merchant.id_number) == (
        "owner", merchant.owner_name, "other", "B1234567")
    assert "sent the ID of its owner" in body(out, ADMIN) and "B1234567" not in body(out, ADMIN)

    out = tap(session, merchant.phone, "m:id")  # shows what we hold, masked, and lets it be replaced
    assert "ending 4567" in body(out, merchant.phone) and "B1234567" not in body(out, merchant.phone)
    assert ("id:replace", "Send another ID") in buttons(out, merchant.phone)


def test_a_pending_shop_from_before_gives_its_id_first(session):
    merchant = make_merchant(session, plan=None, status=MerchantStatus.PENDING, id_number=None)
    assert "Who is behind the shop?" in body(say(session, merchant.phone, "hi"), merchant.phone)
    tap(session, merchant.phone, "id:owner")
    tap(session, merchant.phone, "id:nin")
    say(session, merchant.phone, "CM90001234ABCD")
    out = photo(session, merchant.phone)
    assert "your ID is saved" in body(out, merchant.phone) and "plan:weekly_gold" in rows(out, merchant.phone)


def test_the_id_is_in_a_data_request_and_goes_with_forget(session):
    merchant = make_merchant(session)
    assert "CF90001234ABCD" in privacy.describe(session, merchant.phone)
    privacy.forget(session, merchant.phone, T0)
    assert shop_id.missing(merchant) and merchant.id_photo is None and merchant.id_name is None
