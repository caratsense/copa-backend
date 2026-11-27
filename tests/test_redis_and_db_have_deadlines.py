"""
Nothing this application does to Redis or Postgres may wait forever.

On 2026-11-26 the shop served nothing for eighteen hours. The chain was:

  1. A job took SELECT ... FOR UPDATE on an order, opening a write transaction
     that held a row lock on `orders`.
  2. Inside it, emit_event wrote its event row with db.flush() and then pushed
     the event to Redis. The push was wrapped in try/except and called
     best-effort.
  3. The Redis client had no socket timeout — redis-py's default — and its
     pooled socket, five days old, had died quietly.
  4. The push never returned. **A call that never returns never raises**, so
     the except clause was never reached, the transaction never committed, and
     the row lock was never released.
  5. idle_in_transaction_session_timeout, lock_timeout and statement_timeout
     were all 0, so Postgres killed nothing and every later request that
     touched that order queued behind the lock for ever.

These tests hold each link shut.
"""
from pathlib import Path

import pytest

from app.core.redis_client import (
    CONNECT_TIMEOUT,
    HEALTH_CHECK_INTERVAL,
    SOCKET_TIMEOUT,
    redis_client,
)
from app.db.session import engine, engine_kwargs

APP = Path(__file__).resolve().parent.parent / "app"


# ── The client always carries a deadline ─────────────────────────────────


def test_a_redis_client_cannot_be_built_without_a_socket_timeout():
    """
    The default is None, which means wait for the operating system to give up.

    Read off the built client rather than off the call, so this fails if the
    factory stops applying it as well as if a caller overrides it away.
    """
    client = redis_client("redis://localhost:6379/0")
    kwargs = client.connection_pool.connection_kwargs

    assert kwargs["socket_timeout"] == SOCKET_TIMEOUT
    assert kwargs["socket_connect_timeout"] == CONNECT_TIMEOUT
    assert kwargs["health_check_interval"] == HEALTH_CHECK_INTERVAL
    assert kwargs["socket_keepalive"] is True

    # Short enough to matter. A deadline longer than a request is no deadline.
    assert 0 < SOCKET_TIMEOUT <= 10


def test_a_caller_can_still_choose_its_own_database():
    """
    The factory must not take away what callers legitimately set.

    Asserted with a URL that names no database, because of the trap pinned in
    the next test.
    """
    client = redis_client("redis://localhost:6379", db=2)
    kwargs = client.connection_pool.connection_kwargs
    assert kwargs["db"] == 2
    # ...and still has the deadline.
    assert kwargs["socket_timeout"] == SOCKET_TIMEOUT


def test_a_database_in_the_url_beats_the_db_keyword():
    """
    redis-py reads the database from the URL path, and that wins over db=.

    Pinned because two call sites depend on db=2 to keep their keyspace to
    themselves: the webhook's WhatsApp de-duplication store, and the customer
    conversation flow's state. If REDIS_URL ever gains a path, both silently
    move to the URL's database and start sharing keys with the event queue and
    the OTP throttle.

    This is longstanding behaviour and the factory did not change it — the
    previous code passed db=2 to from_url in exactly the same way. It is
    recorded here so that it is a known quantity rather than a surprise.
    """
    client = redis_client("redis://localhost:6379/0", db=2)
    assert client.connection_pool.connection_kwargs["db"] == 0


def test_every_redis_client_in_the_app_goes_through_the_factory():
    """
    A regression guard with teeth.

    The outage needed only one client built without a timeout. Seven call sites
    each had their own `redis.from_url`, so fixing one fixed one. This fails if
    an eighth appears.
    """
    offenders = []
    for path in APP.rglob("*.py"):
        if path.name == "redis_client.py":
            continue
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            bare = line.strip()
            if bare.startswith("#"):
                continue
            if "from_url(" in bare:
                offenders.append(f"{path.relative_to(APP.parent)}:{number}: {bare}")

    assert not offenders, (
        "build Redis clients with app.core.redis_client.redis_client, "
        "which carries a timeout:\n  " + "\n  ".join(offenders)
    )


# ── Best-effort has to survive the error the deadline now produces ───────


def test_an_event_is_still_recorded_when_the_redis_push_fails(db, monkeypatch):
    """
    The point of the timeout is to turn a hang into an exception. That is only
    an improvement if the exception is actually handled — so prove the DB row
    survives it and the caller returns.
    """
    from app.services import event_service

    class TimingOut:
        def pipeline(self, *a, **kw):
            raise TimeoutError("Timeout reading from socket")

    monkeypatch.setattr(event_service, "_get_redis", lambda: TimingOut())

    event = event_service.emit_event(db, order_id=1, event_type="TEST_EVENT",
                                     payload={"hello": "world"})
    db.commit()

    assert event.id is not None, "the durable audit row must still be written"
    assert event.event_type == "TEST_EVENT"


def test_a_redis_client_that_hangs_cannot_hold_a_transaction_open(db, monkeypatch):
    """
    The same shape as the outage, with the hang made finite.

    A client whose command blocks past its own deadline raises; emit_event
    swallows it; and control returns to the caller, which is what lets the
    surrounding transaction reach its commit and drop its locks. Before the
    fix this call never returned at all.
    """
    from app.services import event_service

    class Hangs:
        def pipeline(self, *a, **kw):
            # What redis-py raises once socket_timeout is reached.
            import redis
            raise redis.exceptions.TimeoutError("Timeout reading from socket")

    monkeypatch.setattr(event_service, "_get_redis", lambda: Hangs())

    event_service.emit_event(db, order_id=1, event_type="LOCK_SAFETY", payload={})
    db.commit()          # the assertion: we get here at all

    from app.models.event import OrderEvent
    assert db.query(OrderEvent).filter(OrderEvent.event_type == "LOCK_SAFETY").count() == 1


# ── The database's own backstops ─────────────────────────────────────────


def test_connections_are_recycled_rather_than_kept_for_ever():
    """The socket that wedged the shop had been open five days."""
    assert engine.pool._recycle == 1800


def test_postgres_connections_carry_both_server_side_deadlines():
    """
    Asserted through engine_kwargs because the suite runs on SQLite, which
    would reject these arguments.
    """
    args = engine_kwargs("postgresql+psycopg2://user:pw@host:5432/db")["connect_args"]
    options = args["options"]

    assert "idle_in_transaction_session_timeout=120000" in options, (
        "without this, an abandoned transaction holds its locks for ever"
    )
    assert "lock_timeout=15000" in options, (
        "without this, a request blocked on a row lock never gives up"
    )
    assert args["connect_timeout"] == 10

    # statement_timeout is deliberately absent; see the comment in session.py.
    assert "statement_timeout" not in options


def test_sqlite_is_not_handed_postgres_connect_args():
    """The test suite's own database must keep working."""
    assert "connect_args" not in engine_kwargs("sqlite:///./local.db")


@pytest.mark.parametrize("url", [
    "postgresql://u:p@h/db",
    "postgresql+psycopg2://u:p@h/db",
    "postgres://u:p@h/db",
])
def test_every_postgres_url_spelling_is_recognised(url):
    """A URL spelled differently must not quietly lose its deadlines."""
    assert "connect_args" in engine_kwargs(url)


# ── And nothing may reach the network without one either ─────────────────


def test_every_outbound_http_call_sets_a_timeout():
    """
    httpx and requests both wait indefinitely by default.

    Every call in the tree happens to set one today. This exists so that stays
    true: an unbounded HTTP call inside a transaction is the same outage with a
    different library.
    """
    import re

    call = re.compile(r"(?:httpx|requests)\.(?:get|post|put|patch|delete|request)\s*\(")
    offenders = []

    for path in APP.rglob("*.py"):
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            if line.strip().startswith("#") or not call.search(line):
                continue
            # Read the whole argument list, which usually spans lines.
            depth, chunk = 0, []
            for probe in lines[index:index + 25]:
                chunk.append(probe)
                depth += probe.count("(") - probe.count(")")
                if depth <= 0 and len(chunk) > 1:
                    break
                if depth == 0 and len(chunk) == 1:
                    break
            if "timeout" not in "\n".join(chunk):
                offenders.append(f"{path.relative_to(APP.parent)}:{index + 1}: {line.strip()}")

    assert not offenders, (
        "these outbound calls can wait for ever; give each one a timeout:\n  "
        + "\n  ".join(offenders)
    )
