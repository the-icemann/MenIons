"""Plan renewals: early renewals wait for the current plan, thank-you drops after a Monthly
renewal (Tuesday, Thursday, Friday only), and the reminders to renew."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app import billing, orders, plans, renewals
from app.clock import KAMPALA
from app.messaging import take_outbox
from app.models import OrderStatus, PlanNotice, PlanRequestStatus, Receipt, ReceiptType
from tests.conftest import book, make_merchant

S = OrderStatus


def kla(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp).replace(tzinfo=KAMPALA).astimezone(UTC)


# Tue 1 Dec 2026 09:00 Kampala. A Monthly plan bought then ends Fri 1 Jan 2027 09:00.
START = kla("2026-12-01 09:00")
END = kla("2027-01-01 09:00")


def pay(session, merchant, plan_key, at):
    request = plans.create_plan_request(session, merchant, plan_key, at=at)
    approval = plans.approve_plan_request(session, request, "+256799999001", at)
    return request, approval


def body(out, phone=None):
    return "\n".join(m.body for m in out if phone is None or m.phone == phone)


# --- Renewing early ----------------------------------------------------------------------------


def test_renewing_the_same_plan_early_waits_for_the_current_one(session):
    merchant = make_merchant(session, plan="monthly_bronze", at=START)
    merchant.drops_left = 12
    request, approval = pay(session, merchant, "monthly_bronze", kla("2026-12-25 10:00"))
    assert approval.start.queued and approval.start.starts == END
    assert merchant.queued_request_id == request.id and request.starts_at == END
    assert (merchant.plan_starts, merchant.drops_left) == (START, 12)  # nothing changed yet
    assert "starts when the current one ends" in plans.start_message(approval.start)

    take_outbox(session)
    renewals.watch(session, END - timedelta(minutes=1))
    assert merchant.queued_request_id == request.id
    renewals.watch(session, END + timedelta(hours=5))  # a late check loses nothing
    assert merchant.queued_request_id is None
    assert (merchant.plan_starts, merchant.drops_left) == (END, 72)
    assert merchant.plan_ends == kla("2027-02-01 09:00")
    assert "Monthly Bronze* plan is active" in body(take_outbox(session), merchant.phone)


def test_running_out_of_drops_starts_the_renewal_at_once(session):
    merchant = make_merchant(session, plan="monthly_bronze", at=START)
    merchant.drops_left = 1
    pay(session, merchant, "monthly_bronze", kla("2026-12-20 10:00"))
    order = book(session, merchant, at=kla("2026-12-20 11:00"))
    assert merchant.drops_left == 0 and order.drop_kind == "plan"
    assert plans.drop_refusal(merchant, kla("2026-12-20 12:00")) == "no_drops_left"
    started = plans.roll_over(session, merchant, kla("2026-12-20 12:00"))
    assert started is not None and merchant.plan_starts == kla("2026-12-20 12:00") and merchant.drops_left == 72


def test_switching_plans_starts_now_and_the_old_drops_expire(session):
    merchant = make_merchant(session, plan="weekly_gold", at=START)
    merchant.drops_left = 7
    _, approval = pay(session, merchant, "monthly_bronze", kla("2026-12-03 10:00"))
    assert not approval.start.queued
    assert (merchant.plan, merchant.drops_left, merchant.queued_request_id) == ("monthly_bronze", 72, None)


def test_a_finished_plan_renews_at_once(session):
    merchant = make_merchant(session, plan="weekly_gold", at=START)
    merchant.drops_left = 0
    _, approval = pay(session, merchant, "weekly_gold", kla("2026-12-03 10:00"))
    assert not approval.start.queued and merchant.drops_left == 28


def test_refunding_a_renewal_that_hasnt_started_leaves_the_current_plan(session):
    merchant = make_merchant(session, plan="monthly_bronze", at=START)
    merchant.drops_left = 12
    request, _ = pay(session, merchant, "monthly_bronze", kla("2026-12-25 10:00"))
    refund = billing.request_refund(session, request, "changed mind", "+256799999001", kla("2026-12-26 10:00"))
    if refund.status != "COMPLETED":
        billing.complete_refund(session, refund, kla("2026-12-26 10:05"))
    assert request.status == PlanRequestStatus.REFUNDED and merchant.queued_request_id is None
    assert (merchant.plan_ends, merchant.drops_left) == (END, 12)


def test_the_receipt_of_a_queued_renewal_runs_from_when_it_starts(session):
    merchant = make_merchant(session, plan="monthly_bronze", at=START)
    merchant.drops_left = 12
    request = plans.create_plan_request(session, merchant, "monthly_bronze", at=kla("2026-12-25 10:00"))
    plans.approve_plan_request(session, request, "+256799999001", kla("2026-12-25 10:00"),
                               efris_fdn="FDN-1", efris_verification_code="VC-1")  # fmt: skip
    receipt = session.execute(
        select(Receipt).where(Receipt.plan_request_id == request.id, Receipt.type == ReceiptType.PLAN_PURCHASE)
    ).scalar_one()
    lines = dict(receipt.snapshot["lines"])
    assert "when the current plan ends (01 Jan 2027" in lines["Plan starts"]  # no dates that could move
    assert "Plan valid until" not in lines


def test_a_receipt_issued_after_the_renewal_started_shows_its_real_dates(session):
    merchant = make_merchant(session, plan="monthly_bronze", at=START)
    merchant.drops_left = 1
    request, approval = pay(session, merchant, "monthly_bronze", kla("2026-12-20 10:00"))
    book(session, merchant, at=kla("2026-12-20 11:00"))  # last drop: the renewal starts now
    plans.roll_over(session, merchant, kla("2026-12-20 12:00"))
    receipt = billing.record_fdn(session, approval.fiscal, "FDN-2", "VC-2", "+256799999001", kla("2026-12-20 13:00"))
    lines = dict(receipt.snapshot["lines"])
    assert lines["Plan valid from"].startswith("20 Dec 2026 12:00") and lines["Plan valid until"].startswith(
        "20 Jan 2027"
    )


# --- Thank-you drops ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("unused", "back", "days"),
    [(0, 0, [0, 0, 0]), (1, 0, [0, 0, 0]), (2, 1, [1, 0, 0]), (5, 2, [1, 1, 0]), (10, 4, [2, 1, 1]),
     (15, 7, [3, 2, 2]), (20, 9, [3, 3, 3]), (30, 12, [4, 4, 4]), (40, 15, [5, 5, 5]), (53, 18, [6, 6, 6])],
)  # fmt: skip
def test_the_give_back_curve(unused, back, days):
    assert plans.thank_you_drops(unused) == back
    assert plans.giveback_schedule(back) == days


def test_the_give_back_never_exceeds_what_was_lost_or_the_caps():
    previous = 0
    for unused in range(0, 93):
        back = plans.thank_you_drops(unused)
        assert back <= unused and back < plans.GIVEBACK_MAX and back >= previous
        assert sum(plans.giveback_schedule(back)) == back
        assert max(plans.giveback_schedule(back)) <= plans.GIVEBACK_DAILY_CAP
        previous = back
    # Can't lose more than the month held: the most back is 22 (Bronze), 23 (Silver), 25 (Gold).
    assert [plans.thank_you_drops(500, k) for k in ("monthly_bronze", "monthly_silver", "monthly_gold")] == [22, 23, 25]


def test_any_monthly_tier_renewed_as_any_monthly_tier_earns_thank_you_drops(session):
    for old, new, back in (("monthly_bronze", "monthly_gold", 7), ("monthly_gold", "monthly_silver", 7),
                           ("weekly_gold", "monthly_gold", 0), ("monthly_gold", "bundle", 0)):  # fmt: skip
        merchant = make_merchant(session, plan=old, at=START)
        merchant.drops_left = 15
        merchant.plan_ends = END
        pay(session, merchant, new, END + timedelta(hours=1))  # within the 3-day grace
        assert merchant.plan == new and merchant.bonus_drops_given == back, (old, new)


def _renewed_with(session, unused):
    merchant = make_merchant(session, plan="monthly_bronze", at=START)
    merchant.drops_left = unused
    pay(session, merchant, "monthly_bronze", kla("2026-12-25 10:00"))
    return merchant, plans.roll_over(session, merchant, END)


def test_the_bonus_days_are_the_tuesday_thursday_friday_of_the_first_week():
    from datetime import date

    # Starting Friday 1 Jan: Fri 1, Tue 5, Thu 7.
    assert plans.bonus_dates(END) == [date(2027, 1, 1), date(2027, 1, 5), date(2027, 1, 7)]
    # Starting Wednesday 6 Jan: Thu 7, Fri 8, Tue 12.
    assert plans.bonus_dates(kla("2027-01-06 10:00")) == [date(2027, 1, 7), date(2027, 1, 8), date(2027, 1, 12)]
    # Any start: always exactly one of each.
    for offset in range(7):
        days = plans.bonus_dates(END + timedelta(days=offset))
        assert sorted(d.weekday() for d in days) == [1, 3, 4]


def test_a_monthly_renewal_gives_drops_back_on_the_first_weeks_bonus_days(session):
    merchant, started = _renewed_with(session, 15)  # 7 back: 3, 2, 2
    assert started.bonus == 7 and merchant.bonus_drops_given == 7
    assert merchant.bonus_drops_until == kla("2027-01-08 00:00")
    message = plans.start_message(started)
    assert "free on the Tuesday, Thursday and Friday of your new month's first week" in message
    assert "(Fri 01 Jan: 3, Tue 05 Jan: 2, Thu 07 Jan: 2)" in message

    friday = END + timedelta(hours=2)
    assert plans.bonus_usable_now(merchant, friday) == 3
    first = [book(session, merchant, at=friday) for _ in range(4)]
    assert [o.drop_kind for o in first] == ["bonus", "bonus", "bonus", "plan"]  # bonus first, then plan drops
    assert (merchant.bonus_drops_left, merchant.drops_left) == (4, 71)
    # Not on other days.
    assert plans.bonus_usable_now(merchant, kla("2027-01-02 10:00")) == 0  # Saturday
    assert book(session, merchant, at=kla("2027-01-04 10:00")).drop_kind == "plan"  # Monday
    # Tuesday opens 2 more; skip it, and Thursday has all 4.
    assert plans.bonus_usable_now(merchant, kla("2027-01-05 10:00")) == 2
    assert plans.bonus_usable_now(merchant, kla("2027-01-06 10:00")) == 0  # Wednesday
    assert plans.bonus_usable_now(merchant, kla("2027-01-07 10:00")) == 4
    # After the first week they're gone, even on the next Friday.
    assert plans.bonus_usable_now(merchant, kla("2027-01-08 10:00")) == 0


def test_merchants_are_reminded_each_bonus_morning_until_the_drops_are_gone(session):
    merchant = make_merchant(session, plan="monthly_bronze", at=kla("2026-12-06 10:00"))  # renews Wed 6 Jan
    merchant.drops_left = 15
    pay(session, merchant, "monthly_bronze", kla("2027-01-02 10:00"))
    plans.roll_over(session, merchant, kla("2027-01-06 10:00"))
    assert merchant.bonus_drops_given == 7  # Thu 7: 3, Fri 8: 2, Tue 12: 2
    take_outbox(session)

    renewals.watch(session, kla("2027-01-07 06:59"))
    assert take_outbox(session) == []
    renewals.watch(session, kla("2027-01-07 07:00"))
    out = take_outbox(session)
    assert "Today you can use *3 free thank-you drops*. Any you don't use carry to Fri 08 Jan." in body(out)
    assert ("m:book", "Book a delivery") in out[0].buttons
    renewals.watch(session, kla("2027-01-07 12:00"))
    assert take_outbox(session) == []  # once a day
    book(session, merchant, at=kla("2027-01-07 12:00"))  # uses 1 of the 3

    renewals.watch(session, kla("2027-01-08 07:30"))
    assert "*4 free thank-you drops* (including 2 carried over). Any you don't use carry to Tue 12 Jan" in body(
        take_outbox(session)
    )
    renewals.watch(session, kla("2027-01-11 07:30"))  # Monday: not a bonus day
    assert take_outbox(session) == []
    renewals.watch(session, kla("2027-01-12 07:30"))
    assert "Last day: *6 free thank-you drops* (including 4 carried over) to use today. They expire tonight." in body(
        take_outbox(session)
    )


def test_no_bonus_morning_message_once_the_drops_are_used_up(session):
    merchant, _ = _renewed_with(session, 15)  # Fri 1 Jan: 3, Tue 5: 2, Thu 7: 2
    take_outbox(session)
    renewals.watch(session, kla("2027-01-01 10:00"))
    assert take_outbox(session) == []  # the renewal message already covered the first day
    for at in ("2027-01-01 10:00", "2027-01-05 10:00", "2027-01-05 10:01", "2027-01-05 10:02", "2027-01-05 10:03"):
        book(session, merchant, at=kla(at))
    assert merchant.bonus_drops_left == 2
    merchant.bonus_drops_left = 0  # say they've used them all
    renewals.watch(session, kla("2027-01-07 07:30"))
    assert take_outbox(session) == []


def test_a_cancelled_order_gives_its_thank_you_drop_back(session):
    merchant, _ = _renewed_with(session, 15)
    order = book(session, merchant, at=END + timedelta(hours=2))
    assert order.drop_kind == "bonus" and plans.bonus_usable_now(merchant, END + timedelta(hours=3)) == 2
    orders.transition(session, order, S.CANCELLED, "merchant", merchant.id, at=END + timedelta(hours=3))
    assert merchant.bonus_drops_left == 7 and order.drop_kind is None
    assert plans.bonus_usable_now(merchant, END + timedelta(hours=3)) == 3


def test_thank_you_drops_work_on_bonus_days_even_with_no_plan_drops_left(session):
    merchant, _ = _renewed_with(session, 20)
    merchant.drops_left = 0
    assert plans.drop_refusal(merchant, END + timedelta(hours=1)) is None  # Friday 1 Jan
    assert plans.drop_refusal(merchant, kla("2027-01-02 10:00")) == "no_drops_left"  # Saturday
    assert plans.next_bonus_day(merchant, kla("2027-01-02 10:00")).isoformat() == "2027-01-05"
    assert plans.drop_refusal(merchant, kla("2027-01-08 10:00")) == "no_drops_left"  # past the first week


def test_renewing_late_counts_within_three_days(session):
    on_time = make_merchant(session, plan="monthly_bronze", at=START)
    on_time.drops_left = 20
    _, approval = pay(session, on_time, "monthly_bronze", END + timedelta(days=2, hours=23))
    assert approval.start.bonus == 9
    too_late = make_merchant(session, plan="monthly_bronze", at=START)
    too_late.drops_left = 20
    _, approval = pay(session, too_late, "monthly_bronze", END + timedelta(days=3, hours=1))
    assert approval.start.bonus == 0 and too_late.bonus_drops_left == 0


def test_only_monthly_to_monthly_earns_thank_you_drops(session):
    merchant = make_merchant(session, plan="weekly_gold", at=START)
    merchant.drops_left = 10
    pay(session, merchant, "weekly_gold", kla("2026-12-05 10:00"))
    started = plans.roll_over(session, merchant, kla("2026-12-08 09:00"))
    assert started.bonus == 0


# --- Reminders ---------------------------------------------------------------------------------


def test_monthly_reminders_low_drops_ending_and_ended_once_each(session):
    merchant = make_merchant(session, plan="monthly_bronze", at=START)
    merchant.drops_left = 11
    take_outbox(session)
    renewals.watch(session, kla("2026-12-15 10:00"))
    assert take_outbox(session) == []
    merchant.drops_left = 10
    renewals.watch(session, kla("2026-12-15 10:01"))
    out = take_outbox(session)
    assert "Only *10 drops* left on your *Monthly Bronze* plan" in body(out)
    assert ("plan:monthly_bronze", "Renew now") in out[0].buttons and out[0].optional
    renewals.watch(session, kla("2026-12-16 10:00"))
    assert take_outbox(session) == []
    renewals.watch(session, kla("2026-12-29 09:00"))  # 3 days before the end
    assert "ends on 01 Jan 2027 09:00 EAT, with 10 drops left" in body(take_outbox(session))
    renewals.watch(session, END + timedelta(hours=1))
    assert "plan ended on 01 Jan 2027" in body(take_outbox(session))
    renewals.watch(session, END + timedelta(hours=2))
    assert take_outbox(session) == []
    kinds = session.execute(select(PlanNotice.kind).where(PlanNotice.merchant_id == merchant.id)).scalars().all()
    assert sorted(kinds) == ["ended", "ending", "low_drops"]


def test_daily_reminders_on_the_last_drop_and_two_hours_before(session):
    merchant = make_merchant(session, plan="daily_gold", at=START)
    merchant.drops_left = 2
    take_outbox(session)
    renewals.watch(session, START + timedelta(hours=21, minutes=59))
    assert take_outbox(session) == []
    renewals.watch(session, START + timedelta(hours=22))
    assert "Daily Gold* plan ends" in body(take_outbox(session))
    other = make_merchant(session, plan="daily_gold", at=START)
    other.drops_left = 1
    renewals.watch(session, START + timedelta(hours=1))
    assert "Only *1 drop* left" in body(take_outbox(session), other.phone)


def test_no_reminders_once_renewed_or_for_long_lapsed_shops(session):
    renewed = make_merchant(session, plan="monthly_bronze", at=START)
    renewed.drops_left = 5
    pay(session, renewed, "monthly_bronze", kla("2026-12-20 10:00"))
    lapsed = make_merchant(session, plan="monthly_bronze", at=START - timedelta(days=60))
    take_outbox(session)
    renewals.watch(session, kla("2026-12-21 10:00"))
    assert take_outbox(session) == []
    assert lapsed.plan_ends < kla("2026-12-21 10:00") - renewals.ENDED_NOTICE_WITHIN


def test_the_ended_reminder_mentions_thank_you_drops_in_the_grace_period(session):
    merchant = make_merchant(session, plan="monthly_bronze", at=START)
    merchant.drops_left = 20
    take_outbox(session)
    renewals.watch(session, END + timedelta(hours=1))
    assert "Renew Monthly by 04 Jan 2027 09:00 EAT and 9 of your unused drops come back free on the Tuesday" in body(
        take_outbox(session)
    )


# --- What the merchant sees ---------------------------------------------------------------------


def test_the_pay_prompt_says_when_the_plan_starts_and_a_second_renewal_is_refused(session, monkeypatch):
    from app import payments
    from tests.test_bots import body as bot_body
    from tests.test_bots import pick

    monkeypatch.setattr(payments, "automatic", lambda: True)
    merchant = make_merchant(session, plan="monthly_bronze")  # from T0
    merchant.drops_left = 12
    assert "starts when your current Monthly Bronze ends" in bot_body(
        pick(session, merchant.phone, "plan:monthly_bronze"))
    assert "its 12 unused drops will expire" in bot_body(pick(session, merchant.phone, "plan:weekly_gold"))
    request = plans.create_plan_request(session, merchant, "monthly_bronze", at=merchant.plan_starts + timedelta(days=2))
    plans.approve_plan_request(session, request, "+256799999001", merchant.plan_starts + timedelta(days=2))
    assert "You've already renewed" in bot_body(pick(session, merchant.phone, "plan:monthly"))  # an old button
