from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker, Session
from typing import Generator

from app.config import get_settings

settings = get_settings()


def engine_kwargs(url: str) -> dict:
    """
    The engine settings for a database URL.

    A function rather than a literal so that the Postgres-only parts can be
    asserted on by a test suite running against SQLite.
    """
    # Postgres in production, SQLite under test. Only the former understands
    # the connect_args below, so they are applied by dialect rather than always.
    is_postgres = url.startswith(("postgresql", "postgres"))

    kwargs: dict = {
        "pool_size": 10,
        "max_overflow": 20,
        "pool_pre_ping": True,
        # Retire a connection after half an hour rather than keeping it for the
        # life of the process. On 2026-11-26 the connection that wedged the shop
        # had been open five days: a long-lived socket across a cloud network
        # dies quietly, and pool_pre_ping only helps if the dead socket answers
        # the ping or refuses it — not if it swallows traffic in silence.
        "pool_recycle": 1800,
    }

    if not is_postgres:
        return kwargs

    kwargs["connect_args"] = {
        # Connecting must not be able to hang either.
        "connect_timeout": 10,
        # Two server-side deadlines, set per connection so they apply to this
        # application without changing the database for every client.
        #
        # idle_in_transaction_session_timeout: Postgres closes a session that
        # holds an open transaction and has gone quiet for two minutes. This is
        # the backstop for what happened on 2026-11-26 — a transaction holding
        # SELECT ... FOR UPDATE on an order while the application blocked on a
        # dead Redis socket, so it never committed and never let the row lock
        # go. It held that lock for eighteen hours and the shop served nothing.
        # Two minutes is comfortably longer than any legitimate request here,
        # including one that sends several WhatsApp messages at a thirty-second
        # timeout each.
        #
        # lock_timeout: a statement waiting on a row lock gives up after
        # fifteen seconds instead of queuing behind it indefinitely. One
        # customer then sees an error, rather than every customer seeing a page
        # that never loads.
        #
        # statement_timeout is deliberately NOT set: the startup migrations and
        # the occasional wide report are legitimately slow, and killing those
        # would trade this outage for a different one.
        "options": (
            "-c idle_in_transaction_session_timeout=120000 "
            "-c lock_timeout=15000"
        ),
    }
    return kwargs


engine = create_engine(settings.DATABASE_URL, **engine_kwargs(settings.DATABASE_URL))

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency — yields a DB session and closes it after the request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
