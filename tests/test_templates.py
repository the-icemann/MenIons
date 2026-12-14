"""The specific WhatsApp templates: valid for Meta, filled in correctly, and used only once approved."""

import re
from datetime import timedelta

import pytest
from sqlalchemy import select

from app import messaging, renewals
from app.bots import effects
from app.config import get_settings
from app.messaging import Outgoing, deliver, take_outbox
from app.models import OrderStatus, Receipt
from app.orders import SideEffect
from app.whatsapp import templates
from app.whatsapp.fake import FakeProvider
from tests.conftest import T0, advance, book, make_merchant, make_rider, phone
from tests.test_bots import tap


@pytest.fixture
def provider():
    fake = FakeProvider()
    messaging.set_provider(fake)
    yield fake
    messaging.set_provider(None)


@pytest.fixture
def approved(monkeypatch):
    def approve(*names, fallback="menions_update"):
        monkeypatch.setattr(get_settings(), "whatsapp_templates", ", ".join(names))
        monkeypatch.setattr(get_settings(), "whatsapp_update_template", fallback)

    return approve


def _placeholders(body):
    return [int(n) for n in re.findall(r"\{\{(\d+)\}\}", body)]


@pytest.mark.parametrize("template", templates.ALL, ids=lambda t: t.name)
def test_each_template_follows_metas_rules(template):
    numbers = _placeholders(template.body)
    assert numbers == list(range(1, len(template.examples) + 1))  # in order, one example each
    assert not re.match(r"\s*\{\{", template.body) and not re.search(r"\}\}[\s.!?]*$", template.body)
    assert re.fullmatch(r"[a-z0-9_]+", template.name) and len(template.body) <= 1024
    assert all(len(label) <= 25 for label in template.quick_replies)
    assert "Menions" in template.body and "Men-Ions" not in template.body
    assert template.definition()["category"] == "UTILITY"


def _filled(items):
    """Every templated message gives exactly the values its template needs, none of them empty."""
    found = {}
    for item in items:
        if item.template:
            template, values = item.template
            assert len(values) == len(template.examples) and all(v and v != "None" for v in values), template.name
            found.setdefault(template.name, []).append((item.phone, values))
    return found


def test_order_messages_carry_their_template(session):
    merchant, rider = make_merchant(session), make_rider(session)
    order = book(session, merchant, customer_agreed_at=T0)
    receipt = session.execute(select(Receipt).where(Receipt.order_id == order.id)).scalars().first()
    effects.run(
        session,
        [SideEffect("notify_customer_booked", order.id), SideEffect("send_receipt", order.id, receipt_id=receipt.id)],
    )
    found = _filled(take_outbox(session))
    assert found["menions_delivery_location"][0][1][1:3] == [merchant.shop_name, order.code]
    assert found["menions_receipt"][0][1][1] == receipt.number

    advance(session, order, rider, OrderStatus.PICKED_UP)
    take_outbox(session)
    effects.run(session, [SideEffect("notify_customer_picked_up", order.id)])
    ((to, values),) = _filled(take_outbox(session))["menions_parcel_picked_up"]
    assert to == order.customer_phone and order.drop_code not in values

    effects.run(session, [SideEffect("notify_order_cancelled", order.id)])
    found = _filled(take_outbox(session))["menions_order_cancelled"]
    assert dict(found) == {
        order.customer_phone: [order.code, f"from {merchant.shop_name}"],
        merchant.phone: [order.code, f"for {order.customer_name}"],
    }


def test_the_buttons_on_the_customer_templates_are_answered(session, provider):
    """WhatsApp sends back a template button's own text: the customer bot must act on it."""
    merchant, rider = make_merchant(session), make_rider(session)
    order = book(session, merchant)
    out = tap(session, order.customer_phone, templates.DELIVERY_LOCATION.quick_replies[0])
    assert [m.kind for m in out if m.phone == order.customer_phone] == ["location_request"]
    advance(session, order, rider, OrderStatus.PICKED_UP)
    out = tap(session, order.customer_phone, templates.PARCEL_ON_THE_WAY.quick_replies[0])
    assert order.drop_code in "".join(m.body for m in out if m.phone == order.customer_phone)


def test_plan_reminders_carry_their_template(session):
    merchant = make_merchant(session)
    renewals.watch(session, merchant.plan_ends - timedelta(hours=2))
    assert _filled(take_outbox(session))["menions_plan_balance"][0][1][1] == str(merchant.drops_left)
    renewals.watch(session, merchant.plan_ends + timedelta(hours=1))
    assert "menions_plan_ended" in _filled(take_outbox(session))


def _item(to, **kwargs):
    item = Outgoing(to, "text", "Order MNI-1 was cancelled.", **kwargs)
    item.use_template(templates.ORDER_CANCELLED, "MNI-1", "from\nGrace")
    return item


def test_an_approved_template_is_used_outside_the_window(session, provider, approved):
    approved("menions_receipt", "menions_order_cancelled")
    deliver(session, [_item(phone())], now=T0)
    (sent,) = provider.sent
    assert sent.payload["template_name"] == "menions_order_cancelled"
    assert [p["text"] for p in sent.payload["components"][0]["parameters"]] == ["MNI-1", "from · Grace"]


def test_one_not_yet_approved_falls_back_to_the_update_template(session, provider, approved):
    approved("menions_receipt")
    deliver(session, [_item(phone())], now=T0)
    (sent,) = provider.sent
    assert sent.payload["template_name"] == "menions_update"
    assert sent.payload["components"][0]["parameters"][0]["text"] == "Order MNI-1 was cancelled."


def test_with_nothing_approved_nothing_is_sent(session, provider, approved):
    approved(fallback="")
    deliver(session, [_item(phone(), optional=True)], now=T0)
    assert provider.sent == []
