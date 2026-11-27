"""
One place that builds Redis clients, so every one of them has a deadline.

redis-py defaults `socket_timeout` to None, which means a command waits for the
operating system to give up on the socket — in practice, forever. That is not a
theoretical risk here.

On 2026-11-26 a pooled Redis connection that had been open five days went dead.
`event_service.emit_event` had already written its event row with `db.flush()`
inside the caller's transaction — a transaction holding `SELECT ... FOR UPDATE`
on an order — and then pushed the event to Redis. The push blocked on the dead
socket and never came back, so the transaction never committed and never
released the row lock. Every later request that touched that order queued
behind it. The shop served nothing for eighteen hours.

The push was wrapped in `try/except` and labelled best-effort. That is worth
remembering: **a call that never returns never raises**, so the except clause
was never reached. "Best-effort" has to mean "with a deadline" or it means
nothing, and that is the whole reason this module exists.

Everything that talks to Redis goes through here.
"""
from __future__ import annotations

import redis

from app.config import get_settings

# Short on purpose. Nothing that uses Redis in this codebase is on a path where
# waiting is better than failing: the event queue has no consumer in the
# deployed configuration, OTP send-throttling fails open, webhook dedupe falls
# back to processing the message, and delivery tracking is re-read seconds
# later. Three seconds is far longer than a healthy round trip to a Redis in
# the same Railway project.
SOCKET_TIMEOUT = 3.0
CONNECT_TIMEOUT = 3.0

# Before handing out a connection idle this long, ping it. This is what catches
# the specific failure above: a socket that died quietly while idle is found and
# replaced rather than written to and waited on.
HEALTH_CHECK_INTERVAL = 30


def redis_client(url: str | None = None, **kwargs) -> redis.Redis:
    """
    A Redis client that always has a deadline.

    Keyword arguments are passed through, so a caller that needs a different
    logical database or non-decoded responses still says so itself; it just
    cannot end up without a timeout by saying nothing.

    Deliberately calls `redis.from_url` rather than constructing a client
    directly: the local development harness swaps that factory for an in-memory
    one, and routing through it keeps that working.
    """
    kwargs.setdefault("decode_responses", True)
    kwargs.setdefault("socket_timeout", SOCKET_TIMEOUT)
    kwargs.setdefault("socket_connect_timeout", CONNECT_TIMEOUT)
    kwargs.setdefault("health_check_interval", HEALTH_CHECK_INTERVAL)
    # Keepalives let the kernel notice a dead peer instead of leaving a socket
    # that looks writable forever.
    kwargs.setdefault("socket_keepalive", True)
    return redis.from_url(url or get_settings().REDIS_URL, **kwargs)
