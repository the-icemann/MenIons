"""The web dashboard: Google sign-in, the authenticator code, and the pages."""

import re
from datetime import timedelta
from urllib.parse import quote

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import messaging, orders, plans
from app.clock import utcnow
from app.config import get_settings
from app.dashboard import auth, totp
from app.db import get_session
from app.main import app
from app.models import (
    AdminAlert,
    AdminEvent,
    AdminSession,
    AdminUser,
    Bike,
    BikeCheck,
    BikePhoto,
    CheckIn,
    Deposit,
    Media,
    MerchantStatus,
    OrderStatus,
    RiderApplication,
    Shift,
)
from tests.conftest import T0, advance, book, make_merchant, make_rider, phone
from tests.test_billing import fake_provider  # noqa: F401 - autouse fixture

EMAIL = "boss@menions.test"


@pytest.fixture
def web(session, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_emails", f"{EMAIL}, Other@Menions.test")
    monkeypatch.setattr(get_settings(), "google_client_id", "client-id")
    monkeypatch.setattr(get_settings(), "google_client_secret", "client-secret")
    monkeypatch.setattr(auth, "google_email", lambda code: {"good": EMAIL, "stranger": "x@evil.test"}.get(code))
    app.dependency_overrides[get_session] = lambda: session
    # https, because the cookies are Secure (PUBLIC_BASE_URL is https in the tests).
    with TestClient(app, base_url="https://testserver") as client:
        yield client
    app.dependency_overrides.clear()


def google(web, code="good"):
    start = web.get("/admin/auth/google", follow_redirects=False)
    assert start.status_code == 303 and start.headers["location"].startswith(auth.GOOGLE_AUTH)
    state = re.search(r"state=([^&]+)", start.headers["location"]).group(1)
    return web.get(f"/admin/auth/callback?code={code}&state={state}", follow_redirects=False)


def csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


def signed_in(web, session):
    """Google, then set up the authenticator app with a correct code."""
    assert google(web).headers["location"] == "/admin/2fa"
    page = web.get("/admin/2fa")
    secret = re.search(r"<code>([A-Z2-7]+)</code>", page.text).group(1)
    code = totp.code_at(secret, totp.step_at(utcnow().timestamp()))
    done = web.post("/admin/2fa", data={"code": code, "csrf": csrf(page.text)}, follow_redirects=False)
    assert done.headers["location"] == "/admin"
    return secret


def test_totp_matches_the_rfc_6238_example():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # "12345678901234567890"
    assert totp.code_at(secret, totp.step_at(59)) == "287082"
    assert totp.verify(secret, "287 082", 59, None) == 1
    assert totp.verify(secret, "287082", 59, 1) is None  # the same code can't be used twice
    assert totp.verify(secret, "287082", 59 + 120, None) is None  # too old
    assert totp.verify(secret, "abcdef", 59, None) is None


def test_every_page_needs_sign_in(web):
    for path in ("/admin", "/admin/orders", "/admin/orders/1", "/admin/orders/1/photos/1", "/admin/bike-photos/1", "/admin/merchants", "/admin/riders/1", "/admin/map.json", "/admin/payments"):
        response = web.get(path, follow_redirects=False)
        assert response.status_code == 303 and response.headers["location"] == "/admin/login", path
    assert "Sign in with Google" in web.get("/admin/login").text


def test_google_alone_is_not_enough(web, session):
    google(web)
    response = web.get("/admin", follow_redirects=False)
    assert response.headers["location"] == "/admin/2fa"


def test_a_stranger_or_a_forged_state_is_refused(web, session):
    assert google(web, "stranger").headers["location"] == "/admin/login?error=denied"
    response = web.get("/admin/auth/callback?code=good&state=made-up", follow_redirects=False)
    assert response.headers["location"] == "/admin/login?error=state"
    assert session.query(AdminSession).count() == 0


def test_setting_up_the_authenticator_and_signing_in_again(web, session):
    secret = signed_in(web, session)
    assert web.get("/admin").status_code == 200
    admin = session.execute(select(AdminUser).where(AdminUser.email == EMAIL)).scalar_one()
    assert admin.totp_enabled_at is not None and admin.totp_secret == secret

    web.post("/admin/logout")
    assert web.get("/admin", follow_redirects=False).headers["location"] == "/admin/login"
    google(web)
    page = web.get("/admin/2fa")
    assert "<svg" not in page.text and "Enter your code" in page.text  # no new QR code
    # The code used a moment ago can't be replayed; the next one works.
    used = totp.code_at(secret, admin.totp_last_step)
    response = web.post("/admin/2fa", data={"code": used, "csrf": csrf(page.text)}, follow_redirects=False)
    assert response.headers["location"] == "/admin/2fa?error=code"
    fresh = totp.code_at(secret, admin.totp_last_step + 1)
    response = web.post("/admin/2fa", data={"code": fresh, "csrf": csrf(page.text)}, follow_redirects=False)
    assert response.headers["location"] == "/admin"


def test_five_wrong_codes_end_the_session(web, session):
    google(web)
    token = csrf(web.get("/admin/2fa").text)
    for _ in range(auth.MAX_FAILED_CODES - 1):
        r = web.post("/admin/2fa", data={"code": "000000", "csrf": token}, follow_redirects=False)
        assert r.headers["location"] == "/admin/2fa?error=code"
    r = web.post("/admin/2fa", data={"code": "000000", "csrf": token}, follow_redirects=False)
    assert r.headers["location"] == "/admin/login?error=codes"
    assert session.query(AdminSession).count() == 0


def test_an_idle_session_expires(web, session):
    signed_in(web, session)
    row = session.execute(select(AdminSession)).scalar_one()
    row.last_seen_at = utcnow() - timedelta(hours=auth.IDLE_HOURS, minutes=1)
    session.flush()
    assert web.get("/admin", follow_redirects=False).headers["location"] == "/admin/login"


def test_removing_someone_from_admin_emails_signs_them_out(web, session, monkeypatch):
    signed_in(web, session)
    monkeypatch.setattr(get_settings(), "admin_emails", "other@menions.test")
    assert web.get("/admin", follow_redirects=False).headers["location"] == "/admin/login"


def _held_shop(session):
    merchant = make_merchant(session, plan=None, status=MerchantStatus.PENDING, shop_name="<b>Shop</b> & Co")
    request = plans.create_plan_request(session, merchant, "weekly_gold", utcnow())
    plans.approve_plan_request(session, request, "+256799999001", utcnow())  # paid by hand
    return merchant, request


def test_approving_a_shop_from_the_dashboard(web, session):
    signed_in(web, session)
    merchant, _ = _held_shop(session)
    approvals = web.get("/admin/approvals").text
    assert f"/admin/merchants/{merchant.id}" in approvals and "&lt;b&gt;Shop&lt;/b&gt; &amp; Co" in approvals

    page = web.get(f"/admin/merchants/{merchant.id}")
    assert "Review this shop" in page.text and "by hand" in page.text
    forged = web.post(f"/admin/merchants/{merchant.id}/approve", data={"csrf": "nope"})
    assert forged.status_code == 403 and merchant.status == MerchantStatus.PENDING

    done = web.post(f"/admin/merchants/{merchant.id}/approve", data={"csrf": csrf(page.text)})
    assert "Approved" in done.text
    session.refresh(merchant)
    assert merchant.status == MerchantStatus.ACTIVE and merchant.reviewed_by == EMAIL and merchant.drops_left == 28


def test_turning_down_a_hand_paid_shop_needs_the_money_sent_back_first(web, session):
    signed_in(web, session)
    merchant, request = _held_shop(session)
    token = csrf(web.get(f"/admin/merchants/{merchant.id}").text)
    url = f"/admin/merchants/{merchant.id}/reject"
    page = web.post(url, data={"csrf": token, "reason": "fake photos"})
    assert "send the money back first" in page.text and merchant.status == MerchantStatus.PENDING
    page = web.post(url, data={"csrf": token, "reason": "fake photos", "returned_by_hand": "yes"})
    assert "Turned down" in page.text
    session.refresh(merchant)
    session.refresh(request)
    assert merchant.status == MerchantStatus.REJECTED and request.status == "REFUNDED"


def test_approving_a_rider_application(web, session):
    signed_in(web, session)
    application = RiderApplication(
        phone=phone(), status="SUBMITTED", name="Okello Peter", permit_number="DL7654321",
        national_id="CM90001234ABCD", privacy_accepted_at=utcnow(), submitted_at=utcnow(), review_token="t" * 32,
    )  # fmt: skip
    session.add(application)
    session.flush()
    page = web.get(f"/admin/applications/{application.id}")
    assert "Okello Peter" in page.text
    done = web.post(f"/admin/applications/{application.id}/approve", data={"csrf": csrf(page.text)})
    assert "approved" in done.text and application.status == "APPROVED" and application.decided_by == EMAIL


def test_pages_show_riders_money_and_the_map(web, session):
    signed_in(web, session)
    now = utcnow()
    rider = make_rider(session, name="Musa K", on_shift=False)
    rider.on_shift = True  # on the shift below
    shift = Shift(rider_id=rider.id, kind="extra", day=now.date(), started_at=now, start_source="message",
                  last_activity_at=now)  # fmt: skip
    session.add(shift)
    session.flush()
    session.add(CheckIn(rider_id=rider.id, shift_id=shift.id, purpose="shift_start", token="tok-" + phone(),
                        requested_at=now, expires_at=now, done_at=now, lat=0.3136, lng=32.5811, accuracy_m=12))
    merchant = make_merchant(session, plan=None, status=MerchantStatus.ACTIVE, pickup_lat=0.31, pickup_lng=32.58)
    waiting = make_merchant(session, plan=None, status=MerchantStatus.PENDING, pickup_lat=0.32, pickup_lng=32.59)
    make_merchant(session, plan=None, status=MerchantStatus.REJECTED, pickup_lat=0.33, pickup_lng=32.6)
    request = plans.create_plan_request(session, merchant, "weekly_gold", now)
    plans.approve_plan_request(session, request, "+256799999001", now)
    session.add(Deposit(deposit_id="d" * 36, plan_request_id=request.id, payer_phone=merchant.phone,
                        provider="MTN_MOMO_UGA", amount_ugx=38_000, status="FAILED", created_at=now, updated_at=now))
    session.flush()

    assert "Musa K" in web.get("/admin/riders").text
    rider_page = web.get(f"/admin/riders/{rider.id}").text
    assert "still on" in rider_page and "±12 m" in rider_page and "0.3136" in rider_page
    live = web.get("/admin/map.json").json()
    assert live["riders"][0]["name"] == "Musa K" and live["riders"][0]["lat"] == 0.3136
    assert any(s["id"] == merchant.id and not s["pending"] for s in live["shops"])
    assert any(s["id"] == waiting.id and s["pending"] for s in live["shops"]) and len(live["shops"]) == 2

    overview = web.get("/admin").text
    assert "UGX 38,000" in overview
    payments = web.get("/admin/payments").text
    assert "By hand" in payments and "failed" in payments
    assert merchant.shop_name in web.get(f"/admin/merchants/{merchant.id}").text
    for path in ("/admin/merchants", "/admin/merchants?status=review", "/admin/receipts", "/admin/conversations",
                 "/admin/map"):  # fmt: skip
        assert web.get(path).status_code == 200, path


def test_connecting_the_kapso_inbox_by_pasting_its_address(web, session):
    signed_in(web, session)
    page = web.get("/admin/conversations")
    token = csrf(page.text)
    assert "must start with https" in web.post("/admin/conversations/kapso", data={"csrf": token, "embed_url": "javascript:x"}).text
    web.post("/admin/conversations/kapso", data={"csrf": token, "embed_url": "https://inbox.kapso.ai/embed/abc"})
    assert '<iframe class="inbox" src="https://inbox.kapso.ai/embed/abc"' in web.get("/admin/conversations").text


# --- Every route is protected ---------------------------------------------------------------------

# The only /admin routes that open without a full sign-in: the sign-in steps themselves.
SIGN_IN_ROUTES = {
    ("GET", "/admin/login"), ("GET", "/admin/auth/google"), ("GET", "/admin/auth/callback"),
    ("POST", "/admin/auth/dev"), ("GET", "/admin/2fa"), ("POST", "/admin/2fa"), ("POST", "/admin/logout"),
}


def _admin_routes():
    for route in app.routes:
        if not getattr(route, "path", "").startswith("/admin"):
            continue
        for method in sorted(route.methods - {"HEAD"}):
            if (method, route.path) not in SIGN_IN_ROUTES:
                yield method, route.path.replace("{merchant_id}", "1").replace("{rider_id}", "1").replace(
                    "{app_id}", "1").replace("{index}", "0").replace("{kind}", "permit").replace("{action}", "approve").replace(
                    "{request_id}", "1").replace("{order_id}", "1").replace("{media_id}", "1").replace("{photo_id}", "1").replace(
                    "{phone}", "%2B256700000001").replace("{signup_id}", "1")


def test_the_route_list_is_complete():
    """A new dashboard page is covered by the checks below automatically."""
    paths = {p for _, p in _admin_routes()}
    assert len(paths) >= 18 and "/admin/merchants/1/approve" in paths and "/admin/map.json" in paths


BACKGROUND_CHECKS = ("/admin/notifications/count",)


def test_no_dashboard_route_opens_without_signing_in(web, session):
    merchant, _ = _held_shop(session)
    for method, path in _admin_routes():
        path = path.replace("/merchants/1", f"/merchants/{merchant.id}")
        response = web.request(method, path, data={"csrf": "x", "reason": "r"}, follow_redirects=False)
        if path in BACKGROUND_CHECKS:  # JSON for the page's script: refused with 401, no redirect
            assert response.status_code == 401 and response.json() == {"signed_in": False}, (method, path)
            continue
        assert response.status_code == 303 and response.headers["location"] == "/admin/login", (method, path)
    assert merchant.status == MerchantStatus.PENDING


def test_google_without_the_code_opens_nothing(web, session):
    merchant, _ = _held_shop(session)
    google(web)
    for method, path in _admin_routes():
        path = path.replace("/merchants/1", f"/merchants/{merchant.id}")
        response = web.request(method, path, data={"csrf": "x", "reason": "r"}, follow_redirects=False)
        if path in BACKGROUND_CHECKS:  # JSON for the page's script: refused with 401, no redirect
            assert response.status_code == 401 and response.json() == {"signed_in": False}, (method, path)
            continue
        assert response.status_code == 303 and response.headers["location"] == "/admin/2fa", (method, path)
    assert merchant.status == MerchantStatus.PENDING


def test_every_form_needs_the_csrf_token(web, session):
    signed_in(web, session)
    merchant, _ = _held_shop(session)
    for method, path in _admin_routes():
        if method != "POST":
            continue
        path = path.replace("/merchants/1", f"/merchants/{merchant.id}")
        response = web.post(path, data={"csrf": "forged", "reason": "r", "embed_url": "https://x.test"})
        assert response.status_code == 403, path
    assert merchant.status == MerchantStatus.PENDING


def test_typed_address_sign_in_only_on_this_machine(web, monkeypatch):
    monkeypatch.setattr(get_settings(), "google_client_id", "")
    monkeypatch.setattr(get_settings(), "google_client_secret", "")
    monkeypatch.setattr(get_settings(), "env", "development")
    # A server left on ENV=development: no typed sign-in.
    response = web.post("/admin/auth/dev", data={"email": EMAIL}, follow_redirects=False)
    assert response.headers["location"] == "/admin/login?error=denied"
    monkeypatch.setattr(get_settings(), "public_base_url", "http://localhost:8000")
    assert auth.dev_login_allowed()


def test_photos_cannot_escape_the_media_folder(web, session, tmp_path):
    signed_in(web, session)
    merchant = make_merchant(session, plan=None)
    secret = tmp_path / "secret.txt"
    secret.write_text("not a photo")
    merchant.sample_photos = [str(secret), "/etc/passwd", "../../etc/passwd"]
    session.flush()
    for i in range(4):
        assert web.get(f"/admin/merchants/{merchant.id}/photos/{i}").status_code == 404


def test_dashboard_pages_are_never_cached_or_framed(web, session):
    signed_in(web, session)
    response = web.get("/admin")
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-frame-options"] == "DENY"
    cookie = next(c for c in web.cookies.jar if c.name == auth.SESSION_COOKIE)
    assert cookie.secure and cookie.has_nonstandard_attr("HttpOnly")


def _kinds(session, email=None):
    q = select(AdminEvent.kind).order_by(AdminEvent.id)
    if email:
        q = q.where(AdminEvent.email == email)
    return list(session.execute(q).scalars())


def test_the_activity_trace_records_sign_ins_failures_and_decisions(web, session):
    google(web, "stranger")
    google(web)
    token = csrf(web.get("/admin/2fa").text)
    web.post("/admin/2fa", data={"code": "000000", "csrf": token}, follow_redirects=False)
    web.post("/admin/logout")
    signed_in(web, session)
    merchant, _ = _held_shop(session)
    page = web.get(f"/admin/merchants/{merchant.id}")
    web.post(f"/admin/merchants/{merchant.id}/approve", data={"csrf": csrf(page.text)})
    web.post("/admin/logout")

    assert _kinds(session, "x@evil.test") == ["refused"]
    assert _kinds(session, EMAIL) == [
        "wrong_code", "two_step_set_up", "signed_in", "shop_approved", "signed_out"
    ]
    approved = session.execute(select(AdminEvent).where(AdminEvent.kind == "shop_approved")).scalar_one()
    assert approved.detail["merchant_id"] == merchant.id and approved.ip and approved.user_agent


def test_the_activity_page_shows_sign_ins_and_registrations(web, session):
    google(web, "stranger")
    signed_in(web, session)
    merchant, _ = _held_shop(session)
    page = web.get("/admin/activity").text
    assert "refused: not an admin" in page and "x@evil.test" in page and "signed in" in page
    assert "shop registered" in page and f"/admin/merchants/{merchant.id}" in page
    only_sign_ins = web.get("/admin/activity?group=sign-ins").text
    assert "shop registered" not in only_sign_ins and "x@evil.test" in only_sign_ins
    one_admin = web.get("/admin/activity?email=x@evil.test").text
    assert "refused: not an admin" in one_admin and "set up authenticator" not in one_admin


def test_five_wrong_codes_are_recorded_as_a_lock_out(web, session):
    google(web)
    token = csrf(web.get("/admin/2fa").text)
    for _ in range(auth.MAX_FAILED_CODES):
        web.post("/admin/2fa", data={"code": "000000", "csrf": token}, follow_redirects=False)
    assert _kinds(session, EMAIL) == ["wrong_code"] * (auth.MAX_FAILED_CODES - 1) + ["locked_out"]


def test_old_sign_in_records_are_deleted_after_a_year(session):
    from app.dashboard import activity
    from app.privacy import purge_old_data

    now = utcnow()
    for days in (activity.ADMIN_EVENT_DAYS + 1, 10):
        session.add(AdminEvent(at=now - timedelta(days=days), email=EMAIL, kind="signed_in"))
    session.flush()
    assert purge_old_data(session, now)["admin_events"] == 1
    assert session.query(AdminEvent).count() == 1


def test_device_names_from_the_browser():
    from app.dashboard.activity import device

    android = "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36"
    assert device(android) == "Chrome on Android"
    assert device("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_1) AppleWebKit/605 Version/17 Safari/605") == "Safari on Mac"
    assert device(None) == "-"


# --- Owners and staff; WhatsApp alerts -----------------------------------------------------------

STAFF = "helper@menions.test"


def _sent():
    return messaging.get_provider().sent  # the FakeProvider from the autouse fixture


def _texts():
    """Admin WhatsApp messages: sent as text, or as the update template outside the 24-hour window."""
    out = []
    for m in _sent():
        if m.method == "send_text":
            out.append(m.payload["text"])
        elif m.method == "send_template":
            out.append(m.payload["components"][0]["parameters"][0]["text"])
    return out


@pytest.fixture
def templated(monkeypatch):
    monkeypatch.setattr(get_settings(), "whatsapp_update_template", "menions_update")


def _as_admin(web, session, monkeypatch):
    """Signed in as an admin who is not an owner."""
    monkeypatch.setattr(get_settings(), "admin_emails", f"{STAFF}")
    monkeypatch.setattr(get_settings(), "owner_emails", EMAIL)
    monkeypatch.setattr(auth, "google_email", lambda code: STAFF)
    signed_in(web, session)


def _application(session):
    application = RiderApplication(
        phone=phone(), status="SUBMITTED", name="Okello Peter", permit_number="DL7654321",
        national_id="CM90001234ABCD", privacy_accepted_at=utcnow(), submitted_at=utcnow(), review_token="t" * 32,
    )  # fmt: skip
    session.add(application)
    session.flush()
    return application


def test_admins_can_approve_a_shop_but_not_turn_one_down(web, session, monkeypatch, templated):
    _as_admin(web, session, monkeypatch)
    merchant, _ = _held_shop(session)
    page = web.get(f"/admin/merchants/{merchant.id}")
    assert page.status_code == 200 and "Admin · approves shops and riders" in page.text
    assert "Approve and start the plan" in page.text and "Turn down and refund" not in page.text

    token = csrf(page.text)
    blocked = web.post(f"/admin/merchants/{merchant.id}/reject",
                       data={"csrf": token, "reason": "x", "returned_by_hand": "yes"})  # fmt: skip
    assert blocked.status_code == 403
    session.refresh(merchant)
    assert merchant.status == MerchantStatus.PENDING
    event = session.execute(select(AdminEvent).where(AdminEvent.kind == "not_permitted")).scalar_one()
    assert event.email == STAFF and event.detail["action"] == "turn down a shop and refund it"
    assert any("helper@menions.test (admin) tried to turn down a shop" in t for t in _texts())

    done = web.post(f"/admin/merchants/{merchant.id}/approve", data={"csrf": token})
    assert "Approved" in done.text
    session.refresh(merchant)
    assert merchant.status == MerchantStatus.ACTIVE and merchant.reviewed_by == STAFF
    trace = web.get("/admin/activity").text
    assert "approved a shop" in trace and STAFF in trace


def test_admins_can_approve_a_rider_but_not_turn_one_down(web, session, monkeypatch):
    _as_admin(web, session, monkeypatch)
    first, second = _application(session), _application(session)
    page = web.get(f"/admin/applications/{first.id}").text
    assert "Approve rider" in page and "Turn down" not in page and "Only an owner can turn a rider down" in page
    blocked = web.post(f"/admin/applications/{first.id}/reject", data={"csrf": csrf(page), "reason": "bad permit"})
    assert blocked.status_code == 403 and first.status == "SUBMITTED"
    web.post(f"/admin/applications/{second.id}/approve", data={"csrf": csrf(page)})
    assert second.status == "APPROVED" and second.decided_by == STAFF


def test_admins_read_chats_but_never_get_the_kapso_inbox(web, session, monkeypatch):
    from app.dashboard import views
    from app.models import AppSetting, Conversation

    monkeypatch.setattr(get_settings(), "whatsapp_provider", "kapso")
    monkeypatch.setattr(get_settings(), "kapso_api_key", "key")
    monkeypatch.setattr(get_settings(), "whatsapp_phone_number_id", "123")
    session.add(AppSetting(key=views.KAPSO_EMBED_KEY, value="https://inbox.kapso.ai/embed/secret"))
    merchant = make_merchant(session)
    session.add(Conversation(phone=merchant.phone, role="merchant", context={}))
    session.flush()
    asked = []

    def fake_get(url, headers, params, timeout):
        asked.append(params)
        return httpx.Response(200, request=httpx.Request("GET", url), json={"data": [
            {"type": "text", "text": {"body": "Book a drop"}, "timestamp": "1765800000", "kapso": {"direction": "inbound"}},
            {"type": "interactive", "interactive": {"button_reply": {"title": "Kampala"}}, "timestamp": "1765800060",
             "kapso": {"direction": "inbound"}},
            {"type": "image", "image": {"caption": "the parcel"}, "created_at": "2025-12-15T12:02:00Z",
             "direction": "outbound", "status": "read"},
        ]})  # fmt: skip

    monkeypatch.setattr(views.httpx, "get", fake_get)
    _as_admin(web, session, monkeypatch)
    page = web.get("/admin/conversations").text
    assert "embed/secret" not in page and "only owners have it" in page
    assert "connect it" not in page and f"/admin/conversations/{quote(merchant.phone)}" in page

    chat = web.get(f"/admin/conversations/{quote(merchant.phone)}").text
    assert "Book a drop" in chat and "tapped: Kampala" in chat and "[photo] the parcel" in chat
    assert chat.index("Book a drop") < chat.index("[photo] the parcel")
    assert "<form" not in chat.split("<main")[-1] and asked[0]["phone_number"] == merchant.phone.lstrip("+")
    event = session.execute(select(AdminEvent).where(AdminEvent.kind == "chat_read")).scalar_one()
    assert event.email == STAFF and event.detail["phone"] == merchant.phone
    assert "read a chat" in web.get("/admin/activity").text

    # The token-like Kapso address can't be changed or removed by an admin either.
    token = session.execute(select(AdminSession)).scalar_one().csrf_token
    assert web.post("/admin/conversations/kapso/remove", data={"csrf": token}).status_code == 403


def test_owners_get_the_kapso_inbox(web, session):
    from app.dashboard import views
    from app.models import AppSetting

    session.add(AppSetting(key=views.KAPSO_EMBED_KEY, value="https://inbox.kapso.ai/embed/secret"))
    session.flush()
    signed_in(web, session)
    assert '<iframe class="inbox" src="https://inbox.kapso.ai/embed/secret"' in web.get("/admin/conversations").text


def test_an_inbox_made_for_another_number_offers_to_reconnect(web, session, monkeypatch):
    from app.dashboard import views
    from app.models import AppSetting

    settings = get_settings()
    monkeypatch.setattr(settings, "whatsapp_provider", "kapso")
    monkeypatch.setattr(settings, "kapso_api_key", "k")
    monkeypatch.setattr(settings, "whatsapp_phone_number_id", "597907523413541")  # the sandbox
    monkeypatch.setattr(views, "create_kapso_embed", lambda: "https://inbox.kapso.ai/embed/sandbox")
    session.add(AppSetting(key=views.KAPSO_EMBED_KEY, value="https://inbox.kapso.ai/embed/real"))
    session.add(AppSetting(key=views.KAPSO_EMBED_NUMBER_KEY, value="1396721740199209"))  # the real number
    session.flush()
    signed_in(web, session)
    page = web.get("/admin/conversations")
    assert "Reconnect the inbox to the current number" in page.text
    web.post("/admin/conversations/kapso", data={"csrf": csrf(page.text)})
    page = web.get("/admin/conversations").text
    assert 'src="https://inbox.kapso.ai/embed/sandbox"' in page and "Reconnect the inbox" not in page


def test_whatsapp_commands_and_money_are_in_the_activity_trace(web, session):
    from tests.test_bots import ADMIN, say

    merchant = make_merchant(session)
    number = merchant.phone  # /forget renames it
    say(session, ADMIN, "/orders")  # only looks: not recorded
    say(session, ADMIN, f"/suspend {number}")
    say(session, ADMIN, "/suspend 0700000000")  # refused: no such shop
    say(session, ADMIN, f"/forget {number}")
    kinds = [(e.kind, e.detail.get("command")) for e in session.execute(select(AdminEvent).order_by(AdminEvent.id)).scalars()]
    assert ("whatsapp_command", f"/suspend {number}") in kinds
    assert any(k == "whatsapp_command_refused" for k, _ in kinds)
    assert not any(c and c.startswith("/orders") for _, c in kinds)
    assert [c for _, c in kinds if c and "forget" in c] == [f"/forget …{number[-3:]}"]  # number not kept

    held, request = _held_shop(session)
    from app import billing

    billing.request_refund(session, request, "shop closed", ADMIN, utcnow())
    session.add(Deposit(deposit_id="d" * 36, plan_request_id=request.id, payer_phone=held.phone,
                        provider="MTN_MOMO_UGA", amount_ugx=1000, status="COMPLETED", completed_at=utcnow()))  # fmt: skip
    session.flush()
    signed_in(web, session)
    trace = web.get("/admin/activity").text
    assert "WhatsApp command" in trace and "/suspend" in trace and "refund" in trace and "payment received" in trace
    money = web.get("/admin/activity?group=money").text
    assert "shop closed" in money and "UGX 1,000" in money and "/suspend" not in money
    assert "/suspend" in web.get("/admin/activity?group=whatsapp").text


def test_owners_get_in_without_being_repeated_in_admin_emails(web, session, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_emails", STAFF)
    monkeypatch.setattr(get_settings(), "owner_emails", EMAIL)
    signed_in(web, session)
    merchant, _ = _held_shop(session)
    page = web.get(f"/admin/merchants/{merchant.id}")
    assert "Owner" in page.text and "Approve and start the plan" in page.text
    web.post(f"/admin/merchants/{merchant.id}/approve", data={"csrf": csrf(page.text)})
    session.refresh(merchant)
    assert merchant.status == MerchantStatus.ACTIVE


def test_without_owner_emails_every_admin_is_an_owner(monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_emails", f"{EMAIL}, {STAFF}")
    monkeypatch.setattr(get_settings(), "owner_emails", "")
    assert auth.is_owner(EMAIL) and auth.is_owner(STAFF) and not auth.is_owner("x@evil.test")


def test_admins_are_told_on_whatsapp_of_sign_ins_and_refusals(web, session, templated):
    admin_phone = get_settings().admin_phone_list[0]
    google(web, "stranger")
    signed_in(web, session)
    texts = _texts()
    assert all(m.phone == admin_phone for m in _sent())
    assert any("someone tried to sign in as x@evil.test" in t for t in texts)
    assert any(f"{EMAIL} set up an authenticator app" in t for t in texts)
    assert any(f"Dashboard sign-in: {EMAIL}" in t for t in texts)

    # A stranger hammering the door: one warning per half hour, but every attempt is in the trace.
    _sent().clear()
    google(web, "stranger")
    google(web, "stranger")
    assert _texts() == []
    assert _kinds(session, "x@evil.test") == ["refused"] * 3


def test_a_routine_sign_in_alert_never_becomes_a_message_not_sent_alert(web, session):
    """Outside the 24-hour window with no template, the sign-in note is skipped quietly; the
    refusal warning is recorded for the overview as usual."""
    google(web, "stranger")
    signed_in(web, session)
    from app.models import AdminAlert

    alerts = session.execute(select(AdminAlert).where(AdminAlert.kind == "message_not_sent")).scalars().all()
    texts = [a.data["text"] for a in alerts]
    assert any("x@evil.test" in t for t in texts) and not any("Dashboard sign-in" in t for t in texts)


def test_a_lock_out_is_reported(web, session, templated):
    google(web)
    token = csrf(web.get("/admin/2fa").text)
    for _ in range(auth.MAX_FAILED_CODES):
        web.post("/admin/2fa", data={"code": "000000", "csrf": token}, follow_redirects=False)
    assert any(f"{EMAIL} was locked out" in t for t in _texts())


# --- Confirming hand payments on the dashboard (the twin of /approve and /reject) ---


def _claimed(session, merchant, plan="weekly_gold"):
    request = plans.create_plan_request(session, merchant, plan, utcnow())
    plans.claim_payment(session, request)
    return request


def test_a_new_shops_payment_can_be_confirmed_and_the_shop_approved_in_one_step(web, session, templated):
    signed_in(web, session)
    merchant = make_merchant(session, plan=None, status=MerchantStatus.PENDING)
    request = _claimed(session, merchant)
    approvals = web.get("/admin/approvals").text
    assert "Payments to confirm (1)" in approvals and request.momo_reference in approvals
    page = web.get(f"/admin/merchants/{merchant.id}").text
    assert "Payment to confirm" in page and "Confirm payment and approve the shop" in page

    done = web.post(f"/admin/payments/{request.id}/confirm", data={"csrf": csrf(page), "approve_shop": "yes"})
    assert "shop approved" in done.text
    session.refresh(merchant)
    session.refresh(request)
    assert request.status == "APPROVED" and request.approved_by == EMAIL
    assert merchant.status == MerchantStatus.ACTIVE and merchant.drops_left == 28
    assert any(e.kind == "payment_confirmed" for e in session.execute(select(AdminEvent)).scalars())
    assert any("is approved" in t for t in _texts())
    assert "Payments to confirm (0)" in web.get("/admin/approvals").text
    again = web.post(f"/admin/payments/{request.id}/confirm", data={"csrf": csrf(page)})
    assert "already confirmed" in again.text


def test_confirming_only_the_payment_leaves_a_new_shop_for_review(web, session):
    signed_in(web, session)
    merchant = make_merchant(session, plan=None, status=MerchantStatus.PENDING)
    request = _claimed(session, merchant)
    token = csrf(web.get(f"/admin/merchants/{merchant.id}").text)
    done = web.post(f"/admin/payments/{request.id}/confirm", data={"csrf": token})
    assert "Review the shop" in done.text
    session.refresh(merchant)
    assert merchant.status == MerchantStatus.PENDING and merchant.held_request_id == request.id
    assert "Shops that paid (or took the free trial) and wait for review (1)" in web.get("/admin/approvals").text


def test_an_active_shops_renewal_starts_when_confirmed(web, session):
    signed_in(web, session)
    merchant = make_merchant(session, plan=None)
    request = _claimed(session, merchant, "daily_gold")
    page = web.get(f"/admin/merchants/{merchant.id}").text
    assert "Confirm payment and start the plan" in page
    done = web.post(f"/admin/payments/{request.id}/confirm", data={"csrf": csrf(page)})
    assert "Daily Gold started" in done.text
    session.refresh(merchant)
    assert merchant.plan == "daily_gold" and merchant.drops_left == 7


def test_a_payment_that_never_arrived(web, session, templated):
    signed_in(web, session)
    merchant = make_merchant(session, plan=None)
    request = _claimed(session, merchant)
    token = csrf(web.get(f"/admin/merchants/{merchant.id}").text)
    done = web.post(f"/admin/payments/{request.id}/reject", data={"csrf": token})
    assert "not received" in done.text
    session.refresh(request)
    assert request.status == "REJECTED" and merchant.plan is None
    assert any("couldn't find your payment" in t for t in _texts())


def test_staff_cannot_confirm_payments(web, session, monkeypatch):
    monkeypatch.setattr(get_settings(), "admin_emails", STAFF)
    monkeypatch.setattr(get_settings(), "owner_emails", EMAIL)
    monkeypatch.setattr(auth, "google_email", lambda code: STAFF)
    signed_in(web, session)
    merchant = make_merchant(session, plan=None, status=MerchantStatus.PENDING)
    request = _claimed(session, merchant)
    assert "Only an owner can confirm a payment" in web.get(f"/admin/merchants/{merchant.id}").text
    token = session.execute(select(AdminSession)).scalar_one().csrf_token
    assert web.post(f"/admin/payments/{request.id}/confirm", data={"csrf": token}).status_code == 403
    session.refresh(request)
    assert request.status == "PAYMENT_CLAIMED"


def test_overview_alerts_are_short_cards_with_repeats_folded(web, session):
    signed_in(web, session)
    now = utcnow()
    for i in range(3):
        session.add(AdminAlert(kind="message_not_sent", at=now - timedelta(minutes=i),
                               data={"phone": "+256780448611", "reason": "outside_24h_window", "text": f"note {i}"}))  # fmt: skip
    session.add(AdminAlert(kind="drop_code_locked", at=now, data={"order_code": "MNI-0042", "attempts": 3}))
    session.add(AdminAlert(kind="something_new", at=now, data={"what": "x"}))
    session.flush()
    page = web.get("/admin").text
    assert page.count('class="alert ') == 4  # + the sign-in alert to ADMIN_PHONES that couldn't be sent
    assert "WhatsApp message not sent" in page and "×3" in page and "0780 448611" in page
    assert "Show the 3 messages" in page and "note 2" in page
    assert "Delivery code locked" in page and "order MNI-0042" in page
    assert "Something new" in page


def test_whatsapp_errors_are_explained_and_folded(web, session):
    signed_in(web, session)
    error = {"code": 131031, "href": "https://developers.facebook.com/docs/whatsapp/cloud-api/support/error-codes/",
             "title": "Business Account locked", "error_data": {"details": "Account has been locked"}}  # fmt: skip
    for i in range(3):
        session.add(AdminAlert(kind="message_failed", at=utcnow() - timedelta(minutes=i),
                               data={"message_id": f"wamid.{i}", "error": error}))  # fmt: skip
    session.add(AdminAlert(kind="message_failed", at=utcnow(), data={"message_id": "wamid.x", "error": "timeout"}))
    session.flush()
    page = web.get("/admin").text
    assert page.count("WhatsApp refused a message") == 2 and "×3" in page and "error 131031" in page
    assert "Business Account locked" in page and "WhatsApp Manager" in page and "Account has been locked" in page
    assert "wamid" not in page and "&#39;code&#39;" not in page  # no raw dict


# --- Deliveries and photos ---------------------------------------------------------------------


def _saved(tmp_path, monkeypatch, name="p.jpg"):
    monkeypatch.setattr(get_settings(), "media_dir", str(tmp_path))
    path = tmp_path / name
    path.write_bytes(b"\xff\xd8\xffjpeg bytes")
    return str(path)


def test_a_delivery_shows_its_photos_and_everything_that_happened(web, session, tmp_path, monkeypatch):
    signed_in(web, session)
    shop, musa, okello = make_merchant(session), make_rider(session), make_rider(session, name="Okello P")
    order = advance(session, book(session, shop), musa, OrderStatus.PICKED_UP)
    orders.transition(session, order, "ASSIGNED", "admin", "+256799999001", {"rider_id": okello.id})
    photo = Media(order_id=order.id, kind="pickup", rider_id=musa.id, url=_saved(tmp_path, monkeypatch), at=T0)
    session.add(photo)
    session.flush()

    listing = web.get("/admin/orders").text
    assert order.code in listing and shop.shop_name in listing and "Okello P" in listing
    assert order.code in web.get(f"/admin/orders?q={order.code.lower()}").text
    assert order.code in web.get(f"/admin/orders?q={order.customer_phone}").text
    assert order.code not in web.get("/admin/orders?status=DELIVERED").text
    assert "No deliveries found" in web.get("/admin/orders?q=nonsense").text

    page = web.get(f"/admin/orders/{order.id}").text
    assert f"/admin/orders/{order.id}/photos/{photo.id}" in page
    assert "Given to Okello P" in page and "taken from Musa K" in page and "Parcel is with" in page
    assert f">{order.drop_code}<" not in page  # the customer's code is nobody else's business
    assert web.get(f"/admin/orders/{order.id}/photos/{photo.id}").content == b"\xff\xd8\xffjpeg bytes"
    other = book(session, shop)
    assert web.get(f"/admin/orders/{other.id}/photos/{photo.id}").status_code == 404
    assert web.get("/admin/orders/999999").status_code == 404


def test_a_photo_that_failed_to_download_is_fetched_when_opened(web, session, tmp_path, monkeypatch, fake_provider):  # noqa: F811, E501
    fake_provider.media.update({"123": b"one", "456": b"two"})
    signed_in(web, session)
    monkeypatch.setattr(get_settings(), "media_dir", str(tmp_path))
    shop = make_merchant(session)
    shop.sample_photos = ["whatsapp-media:123"]
    order = book(session, shop)
    photo = Media(order_id=order.id, kind="pickup", url="whatsapp-media:456", at=T0)
    session.add(photo)
    session.flush()
    assert web.get(f"/admin/merchants/{shop.id}/photos/0").status_code == 200
    assert web.get(f"/admin/orders/{order.id}/photos/{photo.id}").status_code == 200
    assert photo.url.startswith(str(tmp_path)) and shop.sample_photos[0].startswith(str(tmp_path))


def test_a_photo_that_cannot_be_shown_says_why(web, session, tmp_path, monkeypatch, fake_provider):  # noqa: F811
    signed_in(web, session)
    monkeypatch.setattr(get_settings(), "media_dir", str(tmp_path))
    shop = make_merchant(session)
    order = book(session, shop)
    gone = Media(order_id=order.id, kind="pickup", url="whatsapp-media:expired", at=T0)  # WhatsApp no longer has it
    lost = Media(order_id=order.id, kind="pickup", url=str(tmp_path / "lost.jpg"), at=T0)  # wiped by a deploy
    session.add_all([gone, lost])
    session.flush()
    first = web.get(f"/admin/orders/{order.id}/photos/{gone.id}")
    assert first.headers["content-type"].startswith("image/svg") and b"not downloaded" in first.content
    second = web.get(f"/admin/orders/{order.id}/photos/{lost.id}")
    assert b"Photo file missing" in second.content and b"Railway volume" in second.content


@pytest.mark.parametrize("broken", ["empty", "missing"])
def test_a_saved_file_that_is_not_an_image_is_downloaded_again(web, session, tmp_path, monkeypatch, fake_provider, broken):  # noqa: F811, E501
    """Kapso's redirect body was once saved as the photo. The original image message is found in the
    stored webhooks (the rider's phone, around the time the photo was saved) and downloaded again."""
    from app.models import WebhookEvent

    signed_in(web, session)
    monkeypatch.setattr(get_settings(), "media_dir", str(tmp_path))
    rider = make_rider(session)
    order = book(session, make_merchant(session))
    bad = tmp_path / "bad.jpg"
    if broken == "empty":
        bad.write_bytes(b"")  # what the redirect left
    # "missing": the file was saved, then a deploy without a volume wiped it
    photo = Media(order_id=order.id, kind="pickup", rider_id=rider.id, url=str(bad), at=T0)
    session.add(photo)
    raw = {"message": {"id": "wamid.IMG1", "from": rider.phone.lstrip("+"), "type": "image", "image": {"id": "mid9"},
                       "kapso": {"direction": "inbound", "media_url": "https://api.kapso.ai/media/mid9"}}}
    session.add(WebhookEvent(provider_message_id="wamid.IMG1", kind="message", raw=raw, received_at=T0 + timedelta(seconds=1)))
    session.flush()
    fake_provider.media["mid9"] = b"\xff\xd8\xffreal"
    shown = web.get(f"/admin/orders/{order.id}/photos/{photo.id}")
    assert shown.headers["content-type"] == "image/jpeg" and shown.content == b"\xff\xd8\xffreal"
    assert photo.url != str(bad)


def test_a_saved_file_that_is_not_an_image_and_cannot_be_repaired_says_so(web, session, tmp_path, monkeypatch):
    signed_in(web, session)
    monkeypatch.setattr(get_settings(), "media_dir", str(tmp_path))
    order = book(session, make_merchant(session))
    bad = tmp_path / "bad.jpg"
    bad.write_bytes(b"<html>redirect</html>")
    photo = Media(order_id=order.id, kind="pickup", url=str(bad), at=T0)
    session.add(photo)
    session.flush()
    assert b"saved file" in web.get(f"/admin/orders/{order.id}/photos/{photo.id}").content


def test_photos_off_a_volume_are_flagged_in_production(session, monkeypatch, tmp_path):
    from app import worker
    from app.messaging import media_on_volume

    assert media_on_volume("/proc/anything")  # a mount point above it
    monkeypatch.setattr(get_settings(), "media_dir", str(tmp_path))
    monkeypatch.setattr(get_settings(), "env", "production")
    monkeypatch.setattr(worker, "media_on_volume", lambda: False)
    worker.warn_if_photos_not_kept(session, T0)
    alert = session.query(AdminAlert).filter_by(kind="media_not_persistent").one()
    assert alert.data["media_dir"] == str(tmp_path)


def test_the_rider_page_shows_bike_photos(web, session, tmp_path, monkeypatch):
    signed_in(web, session)
    rider, bike = make_rider(session), Bike(code="EV-01")
    session.add(bike)
    session.flush()
    check = BikeCheck(bike_id=bike.id, rider_id=rider.id, kind="problem", at=T0, ok=False, note="Left mirror broken")
    session.add(check)
    session.flush()
    photo = BikePhoto(bike_check_id=check.id, url=_saved(tmp_path, monkeypatch), at=T0)
    session.add(photo)
    session.flush()
    page = web.get(f"/admin/riders/{rider.id}").text
    assert "Left mirror broken" in page and f"/admin/bike-photos/{photo.id}" in page
    assert web.get(f"/admin/bike-photos/{photo.id}").content == b"\xff\xd8\xffjpeg bytes"


def test_the_shop_page_shows_the_id_and_its_photo(web, session, tmp_path, monkeypatch, fake_provider):  # noqa: F811
    fake_provider.media.update({"789": b"\xff\xd8\xffid card"})
    signed_in(web, session)
    monkeypatch.setattr(get_settings(), "media_dir", str(tmp_path))
    shop = make_merchant(session, id_role="representative", id_name="Okello Peter", id_photo="whatsapp-media:789")
    page = web.get(f"/admin/merchants/{shop.id}").text
    assert "Okello Peter (representative)" in page and "CF90001234ABCD" in page
    assert web.get(f"/admin/merchants/{shop.id}/id-photo").content == b"\xff\xd8\xffid card"
    before = make_merchant(session, id_number=None)
    assert "not given yet" in web.get(f"/admin/merchants/{before.id}").text
    assert web.get(f"/admin/merchants/{before.id}/id-photo").status_code == 404
    assert "no ID" in web.get("/admin/merchants").text
