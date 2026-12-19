"""The dashboard's notifications: what needs tackling, the badge, marking alerts handled."""

from datetime import timedelta

from sqlalchemy import select

from app import plans
from app.clock import utcnow
from app.dashboard import auth, notifications
from app.models import AdminAlert, AdminEvent, AdminSession, PlanRequestStatus
from tests.conftest import T0, make_merchant
from tests.test_dashboard import csrf, signed_in, web  # noqa: F401


def _alert(session, kind="message_send_error", phone="+256780448611", at=None):
    a = AdminAlert(kind=kind, at=at or utcnow(), data={"phone": phone, "error": "boom"})
    session.add(a)
    session.flush()
    return a


def test_the_badge_counts_queues_and_open_alerts(session):
    shop = make_merchant(session, plan=None)
    request = plans.create_plan_request(session, shop, "weekly_gold", T0)
    plans.claim_payment(session, request)
    assert request.status == PlanRequestStatus.PAYMENT_CLAIMED
    _alert(session)
    _alert(session, kind="rider_arrived")  # routine news, not work
    s = notifications.summary(session)
    payments = next(q for q in s.queues if q.key == "payments")
    assert payments.count == 1 and s.open_alerts == 1 and s.total == sum(q.count for q in s.queues) + 1
    body = notifications.as_json(s)
    assert {"key": "payments", "label": "payment to confirm", "count": 1, "href": "/admin/approvals#payments"} in body["queues"]


def test_an_alert_marked_handled_leaves_the_list(web, session):  # noqa: F811
    signed_in(web, session)
    first, second = _alert(session), _alert(session)  # the same phone: folded into one card
    other = _alert(session, kind="efris_overdue", phone="")
    page = web.get("/admin/notifications")
    assert "Handled (all 2)" in page.text and 'data-todo' in page.text
    done = web.post("/admin/notifications/done", data={"ids": f"{first.id},{second.id}", "csrf": csrf(page.text)})
    assert done.status_code == 200 and "Marked 2 alerts handled" in done.text
    session.expire_all()
    assert first.resolved_at is not None and first.resolved_by and other.resolved_at is None
    assert "Recently handled" in done.text and first.resolved_by in done.text
    event = session.execute(select(AdminEvent).where(AdminEvent.kind == "alerts_handled")).scalar_one()
    assert event.detail["count"] == 2
    # Done twice: nothing changes, nobody's name is overwritten.
    again = web.post("/admin/notifications/done", data={"ids": str(first.id), "csrf": csrf(page.text)})
    assert "Already handled" in again.text


def test_marking_handled_needs_the_form_token(web, session):  # noqa: F811
    signed_in(web, session)
    a = _alert(session)
    assert web.post("/admin/notifications/done", data={"ids": str(a.id), "csrf": "nope"}).status_code == 403
    session.expire_all()
    assert a.resolved_at is None


def test_the_overview_shows_only_open_alerts_with_a_handled_button(web, session):  # noqa: F811
    signed_in(web, session)
    a = _alert(session, phone="+256780000001")
    b = _alert(session, phone="+256780000002")
    notifications.resolve(session, [b.id], "someone@example.com", utcnow())
    session.flush()
    page = web.get("/admin")
    assert "0780 000001" in page.text and "0780 000002" not in page.text
    assert f'name="ids" value="{a.id}"' in page.text and 'name="back" value="overview"' in page.text
    done = web.post("/admin/notifications/done", data={"ids": str(a.id), "back": "overview", "csrf": csrf(page.text)},
                    follow_redirects=False)  # fmt: skip
    assert done.headers["location"].startswith("/admin?msg=")


def test_the_count_check_does_not_keep_an_idle_session_alive(web, session):  # noqa: F811
    signed_in(web, session)
    row = session.execute(select(AdminSession)).scalar_one()
    seen = utcnow() - timedelta(minutes=30)
    row.last_seen_at = seen
    session.flush()
    r = web.get("/admin/notifications/count")
    assert r.status_code == 200 and "total" in r.json()
    session.expire_all()
    assert abs((row.last_seen_at - seen).total_seconds()) < 1  # not refreshed
    row.last_seen_at = utcnow() - timedelta(hours=auth.IDLE_HOURS, minutes=1)
    session.flush()
    assert web.get("/admin/notifications/count").status_code == 401  # signed out, the badge stops


def test_the_count_check_needs_a_signed_in_admin(web):  # noqa: F811
    r = web.get("/admin/notifications/count")
    assert r.status_code == 401 and r.json() == {"signed_in": False}
