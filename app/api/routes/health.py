import logging

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session
from sqlalchemy import text
import redis
from app.core.redis_client import redis_client

from app.db import get_db
from app.config import get_settings

router = APIRouter(tags=["Health"])
settings = get_settings()
logger = logging.getLogger(__name__)


@router.get("/health/serving")
def serving():
    """
    Can this process still answer a request at all?

    Deliberately synchronous, and deliberately doing nothing.

    Starlette runs `async def` handlers on the event loop and `def` handlers in
    a worker threadpool. On 2026-11-26 it was the threadpool that was
    exhausted: every thread was blocked, so no request was answered for
    eighteen hours while the process stayed up and the event loop stayed
    responsive. An `async def` route here would have replied cheerfully
    throughout, which is worse than having no probe at all — it would have
    reported health during the outage.

    So this is a `def`, with no database, no Redis and no dependencies. It
    answers unless there is no thread left to answer with, which is exactly
    the question the watchdog needs settled.
    """
    return {"serving": True}


@router.get("/health")
def health_check(response: Response, db: Session = Depends(get_db)):
    """Check API, database, and Redis connectivity."""
    status = {"api": "ok", "database": "error", "redis": "error"}

    # Failures are logged, not returned: this endpoint is public, and a driver's
    # error text can carry the database host, port and user.
    # DB check
    try:
        db.execute(text("SELECT 1"))
        status["database"] = "ok"
    except Exception as e:
        logger.error("[HEALTH] Database check failed: %s", e)

    # Redis check
    try:
        r = redis_client()
        r.ping()
        status["redis"] = "ok"
    except Exception as e:
        logger.error("[HEALTH] Redis check failed: %s", e)

    healthy = status["database"] == "ok" and status["redis"] == "ok"

    # The status code has to disagree with the body when something is wrong.
    # This used to answer 200 whatever it found, which meant any monitor
    # keying on the status code — which is most of them, including Railway's
    # own health check — saw a green tick while the shop was unreachable.
    #
    # Only the database makes it a 503. Redis is best-effort everywhere in
    # this codebase: the event queue has no consumer, OTP throttling fails
    # open, webhook de-duplication falls back to processing the message. A
    # Redis blip must not be able to fail a deploy or trip a restart, so it is
    # reported in the body and left out of the verdict.
    if status["database"] != "ok":
        response.status_code = 503

    return {"healthy": healthy, **status}
