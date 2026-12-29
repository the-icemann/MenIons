"""Test setup. Tests run against a real Postgres: a separate <database>_test, rebuilt from the
migration at the start of every run. Each test runs inside a transaction that is rolled back."""

import itertools
import json
import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

ROOT = Path(__file__).resolve().parent.parent
_base = make_url(os.environ.get("DATABASE_URL", "postgresql+psycopg://menions:menions@localhost:5432/menions"))
TEST_URL = _base.set(database=f"{_base.database}_test")

# Set before anything imports app.config. No test can reach a real WhatsApp provider.
os.environ.update(
    DATABASE_URL=TEST_URL.render_as_string(hide_password=False),
    ENV="test",
    WHATSAPP_PROVIDER="fake",
    WHATSAPP_WEBHOOK_SIGNATURE="none",
    WHATSAPP_VERIFY_TOKEN="verify-me",
    COMPANY_NAME="Men-Ions",
    ADMIN_PHONES="+256799999001",
    WHATSAPP_DISPLAY_NUMBER="256700000099",
    MOMO_PAY_NUMBER="0700000099",
    MOMO_PAY_NAME="Men-Ions Ltd",
    WHATSAPP_UPDATE_TEMPLATE="",
    PUBLIC_BASE_URL="https://menions.test",
    MEDIA_DIR="/tmp/menions-test-media",
    PAYMENTS_PROVIDER="manual",
    EFRIS_PROVIDER="manual",
    PAWAPAY_API_TOKEN="",
    PAWAPAY_CALLBACK_TOKEN="",
    DATA_RETENTION_DAYS="90",
    PRIVACY_CONTACT="",
)

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from app import (  # noqa: E402
    orders,
    plans,
    shifts,  # noqa: E402
)
from app.clock import kampala_date  # noqa: E402
from app.models import (  # noqa: E402
    Bike,
    BikeCheck,
    CheckIn,
    Media,
    Merchant,
    MerchantStatus,
    Order,
    OrderStatus,
    Rider,
    Shift,
)

# Tuesday 10 Nov 2026, 12:00 in Kampala.
T0 = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
_counter = itertools.count(1)


@pytest.fixture(scope="session")
def engine():
    admin = create_engine(_base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{TEST_URL.database}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{TEST_URL.database}"'))
    admin.dispose()

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    command.upgrade(config, "head")

    engine = create_engine(TEST_URL)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine):
    connection = engine.connect()
    outer = connection.begin()
    session = Session(bind=connection, join_transaction_mode="create_savepoint", expire_on_commit=False)
    yield session
    session.close()
    outer.rollback()
    connection.close()


@pytest.fixture
def client(session):
    from fastapi.testclient import TestClient

    from app.db import get_session
    from app.main import app

    app.dependency_overrides[get_session] = lambda: session
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def fixture_payload(name: str) -> dict:
    return json.loads((ROOT / "tests" / "fixtures" / f"{name}.json").read_text())


def phone() -> str:
    return f"+2567{next(_counter):08d}"


def make_merchant(session, *, plan="weekly_gold", status=MerchantStatus.ACTIVE, at=T0, **kwargs) -> Merchant:
    # Every shop gives the ID of the person behind it at registration; id_number=None for one from before.
    if kwargs.get("id_number", "given") is not None:
        kwargs.setdefault("id_role", "owner")
        kwargs.setdefault("id_name", "Akello Grace")
        kwargs.setdefault("id_type", "nin")
        kwargs.setdefault("id_number", "CF90001234ABCD")
        kwargs.setdefault("id_photo", "/nowhere/shop-id.jpg")
        kwargs.setdefault("id_given_at", at)
    merchant = Merchant(
        shop_name=kwargs.pop("shop_name", "Kisementi Threads"),
        owner_name="Akello Grace",
        sells="Clothes",
        phone=kwargs.pop("phone", None) or phone(),
        status=status,
        **kwargs,
    )
    if plan:
        plans.activate_plan(merchant, plan, at)
    session.add(merchant)
    session.flush()
    return merchant


def make_rider(session, **kwargs) -> Rider:
    """A rider. On shift (the default) and with no rostered bike given: on shift on a company bike
    they have checked over, so they get jobs (riders work on Menions bikes only)."""
    kwargs.setdefault("privacy_accepted_at", T0)  # an existing rider who has accepted the notice
    kwargs.setdefault("on_shift", True)
    ready = kwargs["on_shift"] and "bike_id" not in kwargs
    rider = Rider(name=kwargs.pop("name", "Musa K"), phone=phone(), **kwargs)
    session.add(rider)
    session.flush()
    if ready:
        bike = Bike(code=f"T-{next(_counter)}", active=True)
        session.add(bike)
        session.flush()
        shift = Shift(rider_id=rider.id, bike_id=bike.id, kind=shifts.EXTRA, day=kampala_date(T0), started_at=T0,
                      start_source="admin", last_activity_at=T0)  # fmt: skip
        session.add(shift)
        session.flush()
        session.add(BikeCheck(bike_id=bike.id, rider_id=rider.id, shift_id=shift.id, kind="receive", at=T0))
        session.flush()
    return rider


def book(session, merchant, *, at=T0, **kwargs) -> Order:
    order, _ = orders.create_order(
        session,
        merchant,
        customer_name=kwargs.pop("customer_name", "Sarah N"),
        customer_phone=kwargs.pop("customer_phone", None) or phone(),
        package=kwargs.pop("package", "2 dresses"),
        at=at,
        **kwargs,
    )
    return order


def add_photo(session, order, kind) -> None:
    session.add(Media(order_id=order.id, kind=kind, url=f"https://example.test/{order.code}-{kind}.jpg"))
    session.flush()


def arrive(session, order, rider, *, at=T0, metres_off=0.0) -> CheckIn:
    """The rider's GPS check-in at the customer's place, done (about `metres_off` north of the pin)."""
    lat = (order.drop_lat or 0.3476) + metres_off / 111_320
    ci = CheckIn(rider_id=rider.id, order_id=order.id, purpose="arrival", token=f"t-{next(_tokens)}",
                 requested_at=at, expires_at=at, done_at=at, lat=lat, lng=order.drop_lng or 32.5825, accuracy_m=10,
                 distance_m=round(metres_off))  # fmt: skip
    session.add(ci)
    session.flush()
    return ci


_tokens = itertools.count(1)


def advance(session, order, rider, to: str, *, at=T0) -> Order:
    """Walk an order forward along the happy path until it reaches `to`."""
    S = OrderStatus
    if order.status == S.BOOKED and to != S.BOOKED:
        order.drop_lat, order.drop_lng = 0.3476, 32.5825
        orders.transition(session, order, S.READY, "customer", at=at)
    if order.status == S.READY and to != S.READY:
        orders.transition(session, order, S.ASSIGNED, "rider", rider.id, at=at)
    if order.status == S.ASSIGNED and to != S.ASSIGNED:
        add_photo(session, order, "pickup")
        orders.transition(session, order, S.PICKED_UP, "rider", rider.id, at=at)
    if order.status == S.PICKED_UP and to == S.DELIVERED:
        add_photo(session, order, "delivery")
        orders.transition(session, order, S.DELIVERED, "rider", rider.id, {"drop_code": order.drop_code}, at=at)
    if order.status == S.PICKED_UP and to == S.FAILED:
        arrive(session, order, rider, at=at)
        orders.transition(session, order, S.FAILED, "rider", rider.id, {"reason": "unreachable"}, at=at)
    assert order.status == to
    return order
