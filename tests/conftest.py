"""
Test harness for the delivery-tracking suite.

Runs the real FastAPI app against a throwaway SQLite database and an in-process
fake Redis, so the tests exercise the actual routes, authorisation dependencies
and WebSocket handlers without needing Postgres or a Redis server.

Environment is configured before any app module is imported, because
`get_settings()` is lru_cached and the first caller freezes the configuration.
"""

import os
import tempfile
from datetime import datetime, timezone

_TMP = tempfile.mkdtemp(prefix="copa-tests-")

os.environ["DATABASE_URL"] = f"sqlite:///{os.path.join(_TMP, 'test.db')}"
os.environ["REDIS_URL"] = "redis://localhost:6379/15"
os.environ["UPLOAD_DIR"] = os.path.join(_TMP, "uploads")
os.environ["JWT_SECRET"] = "test-secret-not-a-real-key"
os.environ["WHATSAPP_ENABLED"] = "false"
os.environ["SMS_ENABLED"] = "false"
# Non-production, but WITHOUT the test-OTP opt-in: the default suite must see
# the same fail-closed authentication production does. Individual tests turn
# DEV_ALLOW_TEST_OTP on where they mean to exercise it.
os.environ["ENVIRONMENT"] = "test"
os.environ.pop("DEV_ALLOW_TEST_OTP", None)

import fakeredis  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.dialects.postgresql import JSONB  # noqa: E402
from sqlalchemy.ext.compiler import compiles  # noqa: E402


# The models use Postgres JSONB. SQLite has no such type, so teach the compiler
# to emit plain JSON there — the columns are only read/written as JSON anyway.
@compiles(JSONB, "sqlite")
def _compile_jsonb_sqlite(type_, compiler, **kw):  # noqa: ANN001
    return "JSON"


from app.core.auth import create_access_token, hash_password  # noqa: E402
from app.db import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.models.address import Address  # noqa: E402
from app.models.order import Order, OrderStatus  # noqa: E402
from app.models.user import User, UserRole  # noqa: E402
from app.services import delivery_tracking  # noqa: E402


@pytest.fixture(autouse=True)
def fresh_db():
    """A clean schema per test — no cross-test leakage of orders or users."""
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
    Base.metadata.drop_all(bind=engine)


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch):
    """
    Swap the tracking service's Redis client for an in-process fake.

    Patches the module-level client directly so every code path — REST, service
    and WebSocket — shares the same instance and sees the same keys.
    """
    server = fakeredis.FakeServer()
    client = fakeredis.FakeStrictRedis(server=server, decode_responses=True)
    monkeypatch.setattr(delivery_tracking, "_client", client)

    # The webhook keeps its own store for WhatsApp message de-duplication. Left
    # unpatched it reaches a real Redis, where the keys outlive the test run:
    # every test that reuses a wamid is then skipped as a duplicate and its
    # order silently never moves. Give each test a fresh fake instead.
    from app.api.routes import webhook as webhook_routes
    monkeypatch.setattr(
        webhook_routes, "_dedupe_client",
        fakeredis.FakeStrictRedis(server=fakeredis.FakeServer(), decode_responses=True),
    )

    # The customer conversation flow keeps a third store: `wa:{phone}` state
    # with a one-hour TTL, plus `wa:pending_signup:{phone}`. Against a live
    # Redis a customer left mid-order stays mid-order for the next test, and
    # for the next run. Its in-process fallback leaks the same way, because it
    # is a module-level dict that nothing resets.
    from app.services import wa_customer_flow
    monkeypatch.setattr(
        wa_customer_flow, "_client",
        fakeredis.FakeStrictRedis(server=fakeredis.FakeServer(), decode_responses=True),
    )
    monkeypatch.setattr(wa_customer_flow, "_memory", {})
    monkeypatch.setattr(wa_customer_flow, "_escalated_memory", {})
    # And the signup's own no-Redis fallback, for the same reason: a half
    # finished signup left in it would make the next test's first message
    # arrive as the answer to a question nobody asked.
    monkeypatch.setattr(webhook_routes, "_signup_memory", {})

    yield client


@pytest.fixture
def broken_redis(monkeypatch):
    """Simulate Redis being unreachable: every command raises."""
    class Dead:
        def __getattr__(self, name):
            def _raise(*a, **kw):
                raise ConnectionError("Redis is down")
            return _raise

    monkeypatch.setattr(delivery_tracking, "_client", Dead())
    yield


@pytest.fixture(autouse=True)
def reset_socket_managers():
    """
    Clear the module-level connection managers between tests.

    They are process-wide singletons holding order-keyed state (including the
    completed-order tombstones). Each test starts from a fresh schema and so
    reuses low order ids, which would otherwise inherit the previous test's
    verdict about "order 1".
    """
    from app.api.routes.websocket import (
        delivery_manager,
        fleet_manager,
        manager,
        rider_sockets,
    )

    def _clear():
        fleet_manager.admins.clear()
        fleet_manager.active_orders.clear()
        fleet_manager.completed_orders.clear()
        delivery_manager.watchers.clear()
        rider_sockets.sockets.clear()
        manager.active.clear()
        manager.admin_connections.clear()

    _clear()
    yield
    _clear()


@pytest.fixture
def wa_secret(monkeypatch):
    """
    Turn WhatsApp on with a known app secret so tests can sign payloads.

    `settings` is an lru_cached singleton shared by every module, so patching
    the attribute reaches all of them.
    """
    from app.config import get_settings

    s = get_settings()
    monkeypatch.setattr(s, "WHATSAPP_APP_SECRET", "test-app-secret")
    monkeypatch.setattr(s, "WHATSAPP_ENABLED", True)
    monkeypatch.setattr(s, "WHATSAPP_PHONE_ID", "test-phone-id")
    monkeypatch.setattr(s, "WHATSAPP_TOKEN", "test-token")
    monkeypatch.setattr(s, "WHATSAPP_WEBHOOK_VERIFY_TOKEN", "test-verify-token")
    yield s


@pytest.fixture(autouse=True)
def sent_messages(monkeypatch):
    """
    Capture outbound WhatsApp payloads at the HTTP boundary.

    Autouse so no test can ever reach the real Meta API, whether or not it
    asked for this fixture.
    """
    captured: list[dict] = []

    def fake_send(payload: dict):
        captured.append(payload)
        return {"messages": [{"id": f"wamid.SENT{len(captured)}"}]}

    from app.services import whatsapp_sender

    monkeypatch.setattr(whatsapp_sender, "_send", fake_send)
    # Uploading a picture does not go through _send - it is a multipart POST
    # to a different endpoint, and it fetches the file over the network
    # first. Stubbed to "no id", which is the path where the picture is sent
    # as a link, so the promise above holds: no test reaches Meta, and none
    # reaches cakeoclock.co.in either.
    monkeypatch.setattr(whatsapp_sender, "_upload_media", lambda url: None)
    return captured


@pytest.fixture(autouse=True)
def reset_template_cache():
    """Template name overrides are memoised; tests may change settings."""
    from app.services import wa_templates

    wa_templates._reset_cache_for_tests()
    yield
    wa_templates._reset_cache_for_tests()


@pytest.fixture(autouse=True)
def reset_rate_limits():
    """
    The limiter's counters are process-wide and every TestClient request comes
    from the same address, so without this one test's requests count against
    the next test's limits.
    """
    from app.core.ratelimit import limiter

    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def db():
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client():
    """
    TestClient *with* lifespan, because `with TestClient(app)` runs it.

    This said "without lifespan" for a long time and that was simply untrue:
    entering the context manager starts it, which is why every run prints a
    column of "[Migration] Skipped" — the startup ALTERs are Postgres syntax
    meeting SQLite, each one caught and logged.

    Worth stating correctly, because it decides what is covered. The lifespan
    also captures the event loop for the sync→async broadcast bridge and starts
    the watchdog, and the watchdog stands itself down outside production, so
    what these tests exercise is the real startup path.
    """
    with TestClient(app) as c:
        yield c


# ─── FACTORIES ────────────────────────────────────────

def make_user(db, name, role, phone=None, on_duty=True, is_active=True):
    user = User(
        name=name,
        phone=phone or f"9{abs(hash(name)) % 1000000000:09d}",
        password_hash=hash_password("test-password"),
        role=role,
        on_duty=on_duty,
        is_active=is_active,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def make_order(db, customer, status=OrderStatus.OUT_FOR_DELIVERY, rider=None,
               address="12 Hazratganj, Lucknow", baker=None,
               fulfilment="DELIVERY", with_proof=True):
    """
    An order to test something else with.

    `with_proof` defaults to True because the pipeline now refuses to advance
    an order that has not been photographed, and almost every test here is
    about something other than photographs — delivery tracking, WhatsApp
    commands, notifications. Without it, each of those would have to stage
    three images to get an order as far as the thing it actually tests.

    Pass with_proof=False to test the gates themselves.
    """
    now = datetime.now(timezone.utc)
    order = Order(
        user_id=customer.id,
        status=status,
        subtotal=1000.0,
        total_price=1000.0,
        fulfilment=fulfilment,
        delivery_address=None if fulfilment == "PICKUP" else address,
        assigned_rider_id=rider.id if rider else None,
        assigned_baker_id=baker.id if baker else None,
        payment_method="COD",
        proof_image="/media/test_bake.jpg" if with_proof else None,
        proof_verified_at=now if with_proof else None,
        handover_image="/media/test_handover.jpg" if with_proof else None,
    )
    db.add(order)
    db.commit()
    db.refresh(order)
    return order


def make_address(db, user, full_address, lat, lng, flat_building=None, landmark=None):
    addr = Address(
        user_id=user.id,
        label="Home",
        full_address=full_address,
        flat_building=flat_building,
        landmark=landmark,
        latitude=lat,
        longitude=lng,
    )
    db.add(addr)
    db.commit()
    db.refresh(addr)
    return addr


def token_for(user):
    return create_access_token(user.id, user.role.value)


def auth(user):
    return {"Authorization": f"Bearer {token_for(user)}"}


@pytest.fixture
def customer(db):
    return make_user(db, "Priya Customer", UserRole.CUSTOMER)


@pytest.fixture
def other_customer(db):
    return make_user(db, "Nosy Customer", UserRole.CUSTOMER)


@pytest.fixture
def admin(db):
    return make_user(db, "Shriya Admin", UserRole.ADMIN)


@pytest.fixture
def rider(db):
    return make_user(db, "Rahul Rider", UserRole.RIDER)


@pytest.fixture
def other_rider(db):
    return make_user(db, "Aman Rider", UserRole.RIDER)


@pytest.fixture
def baker(db):
    return make_user(db, "Bina Baker", UserRole.BAKER)
