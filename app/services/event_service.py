"""
Event System — every state change produces an event.

Events are:
1. Stored in the order_events table (permanent audit trail)
2. Pushed to a Redis queue for async processing (notifications, analytics, etc.)

To add a new event type:
1. Just emit it — event_type is a free-form string, no enum needed.
2. If you want a worker to react to it, add a handler in app/workers/event_worker.py
"""

import json
import logging
import redis
from app.core.redis_client import redis_client
from datetime import datetime, timezone
from sqlalchemy import event as sa_event
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.event import OrderEvent

settings = get_settings()

logger = logging.getLogger(__name__)

REDIS_QUEUE = "order_events"

# Backlog bounds for the event queue. Generous enough that a worker restarting
# loses nothing in practice, small enough that no consumer at all is harmless.
EVENT_QUEUE_MAX = 5000
EVENT_QUEUE_TTL = 7 * 24 * 3600  # a week


def _get_redis():
    """Lazy Redis connection."""
    try:
        return redis_client()
    except Exception:
        return None


def emit_event(
    db: Session,
    order_id: int,
    event_type: str,
    payload: dict | None = None,
) -> OrderEvent:
    """Create an event in DB and push it to Redis."""

    payload = payload or {}

    # 1. Save to database
    event = OrderEvent(
        order_id=order_id,
        event_type=event_type,
        payload=payload,
    )
    db.add(event)
    db.flush()  # get the id without committing (caller controls the transaction)

    # 2. Hand the push to the after-commit hook below. NOT done here.
    #
    # Nothing consumes this queue in the deployed configuration: Railway runs
    # only uvicorn (see start.sh), and app/workers/event_worker.py is wired up
    # in docker-compose for local use. An unbounded LPUSH therefore grew this
    # list forever, in the same Redis instance live delivery tracking depends
    # on. The list is capped and expired so a consumer that never arrives cannot
    # exhaust memory. The OrderEvent row above remains the durable audit trail.
    #
    # It used to push from right here, between the flush and the caller's
    # commit, and that is what took the shop down on 2026-11-26. Callers of
    # this function hold open transactions — several hold SELECT ... FOR UPDATE
    # on an order — so a network call at this point is a network call with a
    # row lock held. Redis had no socket timeout, the push never returned, the
    # commit was never reached and the lock was never released. The shop served
    # nothing for eighteen hours.
    #
    # Queueing it also fixes something quieter: pushing before the commit
    # published events for rows that a rollback then erased. Consumers were
    # told about state changes that never happened.
    _queue_push(db, {
        "event_id": event.id,
        "order_id": order_id,
        "event_type": event_type,
        "payload": payload,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    })

    return event


# ── Publishing, after the fact ───────────────────────────────────────────

# Messages waiting on a session's own commit, kept in Session.info so they
# travel with the session rather than in anything global.
_PENDING = "event_service.pending_pushes"


def _queue_push(db: Session, message: dict) -> None:
    db.info.setdefault(_PENDING, []).append(message)


@sa_event.listens_for(Session, "after_commit")
def _publish_after_commit(session: Session) -> None:
    """
    Push the events whose rows are now durable.

    After the commit, so no transaction is open and no lock is held while this
    talks to the network. The client carries a short socket timeout
    (app/core/redis_client.py), so the worst case here is a brief delay on a
    request that has already done its real work, not a stuck transaction.
    """
    messages = session.info.pop(_PENDING, None)
    if not messages:
        return
    try:
        r = _get_redis()
        if not r:
            return
        pipe = r.pipeline()
        for message in messages:
            pipe.lpush(REDIS_QUEUE, json.dumps(message))
        pipe.ltrim(REDIS_QUEUE, 0, EVENT_QUEUE_MAX - 1)
        pipe.expire(REDIS_QUEUE, EVENT_QUEUE_TTL)
        pipe.execute()
    except Exception as e:                       # noqa: BLE001 — the DB row is the truth
        logger.error("[EventService] Redis push failed for %s event(s): %s",
                     len(messages), e)


@sa_event.listens_for(Session, "after_rollback")
@sa_event.listens_for(Session, "after_soft_rollback")
def _discard_on_rollback(session: Session, *_args) -> None:
    """A rolled-back event never happened, so it is never announced."""
    session.info.pop(_PENDING, None)
