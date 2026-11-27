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
import redis
from app.core.redis_client import redis_client
from datetime import datetime, timezone
from sqlalchemy.orm import Session

from app.config import get_settings
from app.models.event import OrderEvent

settings = get_settings()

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

    # 2. Push to Redis (best-effort — don't fail the request if Redis is down)
    #
    # Nothing consumes this queue in the deployed configuration: Railway runs
    # only uvicorn (see start.sh), and app/workers/event_worker.py is wired up
    # in docker-compose for local use. An unbounded LPUSH therefore grew this
    # list forever, in the same Redis instance live delivery tracking depends
    # on. The list is capped and expired so a consumer that never arrives cannot
    # exhaust memory. The OrderEvent row above remains the durable audit trail.
    try:
        r = _get_redis()
        if r:
            message = json.dumps({
                "event_id": event.id,
                "order_id": order_id,
                "event_type": event_type,
                "payload": payload,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })
            pipe = r.pipeline()
            pipe.lpush(REDIS_QUEUE, message)
            pipe.ltrim(REDIS_QUEUE, 0, EVENT_QUEUE_MAX - 1)
            pipe.expire(REDIS_QUEUE, EVENT_QUEUE_TTL)
            pipe.execute()
    except Exception as e:
        # Log but don't crash — the DB record is the source of truth
        print(f"[EventService] Redis push failed: {e}")

    return event
