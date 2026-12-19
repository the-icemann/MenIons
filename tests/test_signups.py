"""Website sign-ups: posted by menions.com, activated by hand on Kapso's sandbox."""

from urllib.parse import unquote

from sqlalchemy import select

from app.config import get_settings
from app.models import AdminEvent, Signup, SignupStatus
from tests.conftest import make_merchant
from tests.test_bots import ADMIN, body, say
from tests.test_dashboard import csrf, signed_in, web  # noqa: F401 - web is a fixture

SECRET = "s" * 32
SHOP = {"kind": "shop", "name": "Grace Akello", "phone": "0772 555 111", "shop_name": "Mama's Shoes",
        "sells": "Shoes", "area": "Nakasero", "agreed": True}  # fmt: skip


def _post(web, payload, secret=SECRET):  # noqa: F811
    return web.post("/signups", json=payload, headers={"X-Signup-Secret": secret})


def _sandbox(monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "signup_secret", SECRET)
    monkeypatch.setattr(s, "whatsapp_sandbox", True)
    monkeypatch.setattr(s, "whatsapp_display_number", "56920403095")


def test_a_sign_up_is_saved_once_and_the_admins_are_told(web, session, monkeypatch):  # noqa: F811
    _sandbox(monkeypatch)
    sent = []
    monkeypatch.setattr("app.signups.deliver", lambda s, items, now: sent.extend(items))
    assert _post(web, SHOP).json() == {"status": "ok"}
    assert _post(web, {**SHOP, "area": "Kololo"}).json() == {"status": "ok"}  # sent twice: updated, not doubled
    rows = session.execute(select(Signup)).scalars().all()
    assert len(rows) == 1 and rows[0].phone == "+256772555111" and rows[0].area == "Kololo"
    assert rows[0].status == SignupStatus.NEW
    alerts = [m for m in sent if m.phone == ADMIN]
    assert len(alerts) == 1 and "Mama's Shoes" in alerts[0].body


def test_the_website_must_know_the_secret_and_send_good_details(web, session, monkeypatch):  # noqa: F811
    _sandbox(monkeypatch)
    assert _post(web, SHOP, secret="wrong").status_code == 401
    monkeypatch.setattr(get_settings(), "signup_secret", "")
    assert _post(web, SHOP, secret="").status_code == 401  # no secret set: refused
    monkeypatch.setattr(get_settings(), "signup_secret", SECRET)
    assert _post(web, {**SHOP, "phone": "12345"}).status_code == 422
    assert _post(web, {**SHOP, "shop_name": ""}).status_code == 422
    assert _post(web, {**SHOP, "agreed": False}).status_code == 422
    assert _post(web, {**SHOP, "kind": "boss"}).status_code == 422
    assert session.execute(select(Signup)).first() is None


def test_someone_already_with_us_is_told_so(web, session, monkeypatch):  # noqa: F811
    _sandbox(monkeypatch)
    make_merchant(session, phone="+256772555111")
    assert _post(web, SHOP).json() == {"status": "known"}


def test_an_admin_saves_the_code_and_gets_a_ready_message(web, session, monkeypatch):  # noqa: F811
    _sandbox(monkeypatch)
    monkeypatch.setattr("app.signups.deliver", lambda s, items, now: None)
    _post(web, {"kind": "rider", "name": "Musa Kato", "phone": "0701 222 333", "agreed": True})
    signed_in(web, session)
    page = web.get("/admin/signups")
    assert "Musa Kato" in page.text and "Waiting (1)" in page.text
    assert get_settings().kapso_sandbox_url in page.text
    signup = session.execute(select(Signup)).scalar_one()
    page = web.post(f"/admin/signups/{signup.id}/code", data={"csrf": csrf(page.text), "code": "ab12cd"})
    assert signup.status == SignupStatus.CODE_SENT and signup.code == "ab12cd"  # case kept: Kapso's is case-sensitive
    link = unquote(page.text.split('href="https://wa.me/256701222333?text=')[1].split('"')[0])
    assert "*Menions services*" in link and "+56 9 2040 3095" in link
    assert "https://wa.me/56920403095?text=ab12cd" in link and "apply as a rider" in link
    assert session.execute(select(AdminEvent).where(AdminEvent.kind == "signup_code")).scalar_one()


def test_writing_to_the_bot_activates_the_sign_up_and_the_welcome_asks_to_save_the_number(web, session, monkeypatch):  # noqa: F811
    _sandbox(monkeypatch)
    monkeypatch.setattr("app.signups.deliver", lambda s, items, now: None)
    _post(web, SHOP)
    out = say(session, "+256772555111", "hi")
    signup = session.execute(select(Signup)).scalar_one()
    assert signup.status == SignupStatus.ACTIVATED and signup.activated_at is not None
    assert "save this number as *Menions services*" in body(out, "+256772555111")


def test_no_save_note_off_the_sandbox(session):
    out = say(session, "+256772555999", "hi")
    assert "Menions services" not in body(out, "+256772555999")


def test_a_pasted_secret_with_a_trailing_newline_still_matches(web, session, monkeypatch):  # noqa: F811
    _sandbox(monkeypatch)
    monkeypatch.setattr(get_settings(), "signup_secret", SECRET + "\n")
    monkeypatch.setattr("app.signups.deliver", lambda s, items, now: None)
    assert _post(web, SHOP).json() == {"status": "ok"}


def test_kapsos_open_whatsapp_link_is_accepted_in_place_of_a_code(monkeypatch):
    from app.signups import activation_text

    monkeypatch.setattr(get_settings(), "whatsapp_display_number", "56920403095")
    bot = "56920403095"
    assert activation_text(f"https://wa.me/{bot}?text=Activate%20Kx9pQ2") == "Activate Kx9pQ2"
    assert activation_text(f"https://api.whatsapp.com/send?phone={bot}&text=Kx9pQ2") == "Kx9pQ2"
    assert activation_text(f"  wa.me/{bot}?text=Kx9pQ2 ") == "Kx9pQ2"
    assert activation_text("Kx9pQ2") == "Kx9pQ2"
    assert activation_text("https://wa.me/256700000000?text=Kx9pQ2") is None  # not our number
    assert activation_text(f"https://wa.me/{bot}") is None  # nothing to send
    assert activation_text("https://evil.example/56920403095?text=x") is None
    assert activation_text("not a code!") is None
