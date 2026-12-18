"""/moveback: back on the real number after the sandbox, with extra plan days for everyone."""

from datetime import timedelta

from app import plans
from app.models import MerchantStatus
from tests.conftest import T0, make_merchant, make_rider
from tests.test_bots import ADMIN, body, fake_provider, say  # noqa: F401  (fake_provider is a fixture)


def test_moveback_first_shows_what_it_will_do_and_changes_nothing(session):
    shop = make_merchant(session, plan="monthly_bronze")
    end = shop.plan_ends
    out = say(session, ADMIN, "/moveback 5")
    assert "adds 5 days to 1 plans" in body(out, ADMIN)
    assert "/moveback 5 confirm" in body(out, ADMIN)
    assert shop.plan_ends == end
    assert body(out, shop.phone) == ""


def test_moveback_extends_running_plans_and_tells_every_client(session):
    running = make_merchant(session, plan="monthly_bronze")
    lapsed_during = make_merchant(session, plan="weekly_gold", at=T0 - timedelta(days=9))  # ended 2 days ago
    long_gone = make_merchant(session, plan="weekly_gold", at=T0 - timedelta(days=30))
    bundle = make_merchant(session, plan="bundle")
    no_plan = make_merchant(session, plan=None, status=MerchantStatus.PENDING)
    suspended = make_merchant(session, plan="monthly_bronze", status=MerchantStatus.SUSPENDED)
    rider = make_rider(session)
    ends = {m.id: m.plan_ends for m in (running, lapsed_during, long_gone, bundle, suspended)}

    out = say(session, ADMIN, "/moveback 5 confirm")

    assert running.plan_ends == ends[running.id] + timedelta(days=5)
    assert lapsed_during.plan_ends == ends[lapsed_during.id] + timedelta(days=5)  # running again for 3 days
    assert plans.plan_active(lapsed_during, T0 + timedelta(hours=1))
    assert long_gone.plan_ends == ends[long_gone.id]
    assert plans.never_ends(bundle.plan_ends)
    assert suspended.plan_ends == ends[suspended.id]

    assert "5 extra days" in body(out, running.phone)
    assert "official WhatsApp number" in body(out, long_gone.phone) and "renew" in body(out, long_gone.phone)
    assert "no expiry" in body(out, bundle.phone)
    assert "choose a plan" in body(out, no_plan.phone)
    assert body(out, suspended.phone) == ""
    assert "official WhatsApp number" in body(out, rider.phone)
    assert "Done: 2 plans" in body(out, ADMIN)


def test_moveback_runs_only_once(session):
    shop = make_merchant(session, plan="monthly_bronze")
    say(session, ADMIN, "/moveback 5 confirm")
    end = shop.plan_ends
    out = say(session, ADMIN, "/moveback 5 confirm")
    assert "Already done" in body(out, ADMIN)
    assert shop.plan_ends == end


def test_moveback_wants_a_sensible_number_of_days(session):
    assert "whole number" in body(say(session, ADMIN, "/moveback 0"), ADMIN)
    assert "whole number" in body(say(session, ADMIN, "/moveback lots"), ADMIN)
    assert "whole number" in body(say(session, ADMIN, "/moveback 400 confirm"), ADMIN)
