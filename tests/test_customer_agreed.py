"""We only write first to customers who agreed: the shop is asked, and the answer is kept."""

from datetime import timedelta

from sqlalchemy import select

from app.bots import effects
from app.messaging import take_outbox
from app.models import Conversation, Order, OrderStatus
from app.orders import SideEffect
from tests.conftest import T0, book, make_merchant, phone
from tests.test_bots import body, buttons, pin, say, tap, to


def _to_the_question(session, merchant, customer):
    tap(session, merchant.phone, "m:book")
    say(session, merchant.phone, "Sarah N")
    say(session, merchant.phone, customer)
    say(session, merchant.phone, "2 dresses")
    return tap(session, merchant.phone, "notes:none")


def _latest(session, merchant):
    return session.execute(
        select(Order).where(Order.merchant_id == merchant.id).order_by(Order.id.desc()).limit(1)
    ).scalar_one()


def test_a_customer_who_agreed_is_messaged_and_asked_about_only_once(session):
    merchant, customer = make_merchant(session), phone()
    assert "agreed to get WhatsApp messages" in body(_to_the_question(session, merchant, customer))
    assert "Agreed to our messages: yes" in body(tap(session, merchant.phone, "agreed:yes"))
    out = tap(session, merchant.phone, "book:yes")
    order = _latest(session, merchant)
    assert order.customer_agreed_at is not None
    assert [m.kind for m in to(out, customer)] == ["location_request"]

    out = _to_the_question(session, merchant, customer)  # the next booking goes straight to the summary
    assert ("book:yes", "Confirm") in buttons(out, merchant.phone) and "messages: yes" in body(out)
    tap(session, merchant.phone, "book:yes")
    assert _latest(session, merchant).customer_agreed_at == order.customer_agreed_at


def test_a_customer_who_has_not_agreed_hears_nothing_until_they_write(session):
    merchant, customer = make_merchant(session), phone()
    _to_the_question(session, merchant, customer)
    assert "Agreed to our messages: not yet" in body(tap(session, merchant.phone, "agreed:no"))
    out = tap(session, merchant.phone, "book:yes")
    order = _latest(session, merchant)
    assert order.status == OrderStatus.BOOKED and order.customer_agreed_at is None
    assert to(out, customer) == []
    assert "wa.me" in body(out, merchant.phone) and "We won't message them until they write" in body(out)

    effects.run(session, [SideEffect("notify_order_cancelled", order.id)])
    out = take_outbox(session)
    assert to(out, customer) == [] and len(to(out, merchant.phone)) == 1

    # Their own message through the link opens the conversation.
    assert to(say(session, customer, order.code), customer)[0].kind == "location_request"
    pin(session, customer)
    assert order.status == OrderStatus.READY
    effects.run(session, [SideEffect("notify_order_cancelled", order.id)])
    assert len(to(take_outbox(session), customer)) == 1


def test_anything_but_an_answer_asks_again(session):
    merchant = make_merchant(session)
    _to_the_question(session, merchant, phone())
    out = say(session, merchant.phone, "ok")
    assert ("agreed:no", "Not yet") in buttons(out, merchant.phone)
    tap(session, merchant.phone, "book:yes")  # an old Confirm button can't skip the question
    assert session.execute(select(Order).where(Order.merchant_id == merchant.id)).first() is None


def test_one_customers_yes_is_not_carried_to_the_next(session):
    merchant = make_merchant(session)
    _to_the_question(session, merchant, phone())
    tap(session, merchant.phone, "agreed:yes")
    tap(session, merchant.phone, "book:redo")
    say(session, merchant.phone, "Paul K")
    say(session, merchant.phone, phone())
    assert session.get(Conversation, merchant.phone).context["agreed_at"] is None


def test_another_shops_answer_or_an_old_message_does_not_count(session):
    mine, other, customer = make_merchant(session), make_merchant(session), phone()
    book(session, other, customer_phone=customer, customer_agreed_at=T0)
    assert "agreed to get WhatsApp messages" in body(_to_the_question(session, mine, customer))
    order = book(session, mine, customer_phone=customer, at=T0 + timedelta(days=1))
    session.add(Conversation(phone=customer, role="customer", context={}, last_inbound_at=T0))
    session.flush()
    assert not effects.may_message_customer(session, order)
