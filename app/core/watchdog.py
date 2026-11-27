"""
The last line of defence: notice that we have stopped serving, and act on it.

WHY THIS EXISTS
---------------
On 2026-11-26 this service stopped answering at 19:04 and was still not
answering when somebody restarted it by hand eighteen hours later. Nothing
raised an alarm, because from the outside everything looked well:

  - Railway reported the deployment SUCCESS the whole time.
  - The process was up. Memory sat at 0.13GB of 24. CPU was zero.
  - /health was never asked, and would have returned HTTP 200 anyway.

What had actually happened is that every worker thread was blocked, so no
request was ever answered. Customers waited — the edge recorded 16s, 32s, two
minutes, and one wait of five — and then their browsers gave up.

A process that is up but serving nothing is the hardest kind of failure to
notice, so this module exists to notice it from the inside and to end the
process. Railway then restarts the container, which is the one thing that was
known to fix it.

HOW IT PROBES, AND WHY IT MATTERS
---------------------------------
The watchdog asks the server a question over real HTTP, on the loopback
address, exactly as a customer's request would arrive.

It probes GET /health/serving, which is deliberately a **synchronous** route
holding no dependencies. That is the whole trick. Starlette runs `async def`
handlers on the event loop but `def` handlers in a worker threadpool, and it
was the threadpool that was exhausted. An async probe route would have replied
cheerfully throughout the outage this module is built to catch, and the
watchdog would have concluded all was well.

So: a sync route, no database, no Redis, no work — it answers unless there is
no thread left to answer with.

BEFORE IT EXITS
---------------
It writes a diagnostic snapshot to the logs first: any session holding an
open transaction, and anything blocked behind one, read on a fresh connection.
That is included because of how the 26 November incident went — the cause was
only ever visible inside Postgres, and restarting the service destroyed the
evidence. Next time the evidence is in the log before the restart happens.

WHAT IT WILL NOT DO
-------------------
- It will not act during the grace period after boot.
- It will not act on one bad probe. It wants several in a row.
- It does not run outside production unless asked, so tests and local
  development are never killed by it.
"""
from __future__ import annotations

import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

# The route the watchdog asks for. Sync, dependency-free; see the module note.
PROBE_PATH = "/health/serving"


def _diagnostic_snapshot() -> None:
    """
    Log what Postgres can see about stuck work, on a connection of our own.

    Deliberately does not use the application's session or pool: if the pool is
    where the problem is, borrowing from it is how this function joins the
    queue instead of reporting on it. Short timeouts throughout — this runs
    seconds before the process ends and must not be what delays that.
    """
    try:
        from sqlalchemy import create_engine, text
        from sqlalchemy.pool import NullPool

        from app.config import get_settings

        settings = get_settings()
        if not settings.DATABASE_URL.startswith(("postgresql", "postgres")):
            return

        engine = create_engine(
            settings.DATABASE_URL,
            poolclass=NullPool,
            connect_args={
                "connect_timeout": 5,
                "options": "-c statement_timeout=5000 -c lock_timeout=2000",
            },
        )
        with engine.connect() as conn:
            held = conn.execute(text("""
                select pid, state, wait_event_type, wait_event,
                       extract(epoch from (now() - xact_start))::int as xact_age_s,
                       left(coalesce(query, ''), 120) as q
                  from pg_stat_activity
                 where datname is not null
                   and pid <> pg_backend_pid()
                   and (state <> 'idle' or xact_start is not null)
                 order by xact_start nulls last
            """)).fetchall()
            for row in held:
                logger.error("[WATCHDOG] session %s", tuple(row))

            blocked = conn.execute(text("""
                select pid, pg_blocking_pids(pid) as blocked_by
                  from pg_stat_activity
                 where cardinality(pg_blocking_pids(pid)) > 0
            """)).fetchall()
            for row in blocked:
                logger.error("[WATCHDOG] blocked %s", tuple(row))

            if not held and not blocked:
                logger.error(
                    "[WATCHDOG] Postgres shows nothing stuck, so the block is "
                    "inside this process rather than in the database."
                )
        engine.dispose()
    except Exception as e:                       # noqa: BLE001 — diagnosis is best-effort
        logger.error("[WATCHDOG] could not read the database for diagnosis: %s", e)


def _probe(url: str, timeout: float) -> bool:
    """True if the server answered its own probe in time."""
    try:
        import httpx

        resp = httpx.get(url, timeout=timeout)
        return resp.status_code < 500
    except Exception:
        return False


def _run(url: str, interval: float, timeout: float, allowed_failures: int,
         grace: float) -> None:
    # WARNING rather than INFO, and not because this is alarming. Production
    # filters app-logger INFO, so after the first deploy the only way to show
    # the watchdog was running at all was to read loopback hits out of the
    # access log. "Is my protection on?" has to be answerable from the log.
    logger.warning(
        "[WATCHDOG] watching %s every %ss; will end the process after %s "
        "consecutive failures", url, interval, allowed_failures,
    )
    time.sleep(grace)

    consecutive = 0
    # Until the probe has worked once, a failure means the watchdog cannot see
    # the server — wrong port, missing httpx, a route that never got
    # registered — rather than that the server has stopped answering. Acting on
    # that would turn a watchdog bug into a restart loop, which is worse than
    # the fault it guards against. So it stays its hand until it has proof it
    # can see a healthy server.
    ever_succeeded = False

    while True:
        if _probe(url, timeout):
            if consecutive:
                logger.warning(
                    "[WATCHDOG] serving again after %s failed probe(s)", consecutive
                )
            if not ever_succeeded:
                logger.warning("[WATCHDOG] probe reachable; now armed.")
            ever_succeeded = True
            consecutive = 0
        else:
            consecutive += 1
            logger.error(
                "[WATCHDOG] probe %s did not answer within %ss (%s in a row, "
                "acting at %s)", url, timeout, consecutive, allowed_failures,
            )
            if not ever_succeeded:
                logger.error(
                    "[WATCHDOG] not armed — the probe has not succeeded once "
                    "since boot, so this looks like a watchdog misconfiguration "
                    "rather than a wedged server. Taking no action."
                )
            elif consecutive >= allowed_failures:
                logger.error(
                    "[WATCHDOG] this process has not served a request for about "
                    "%.0f seconds. Collecting diagnosis, then exiting so the "
                    "platform restarts it.", consecutive * (interval + timeout),
                )
                _diagnostic_snapshot()
                logger.error("[WATCHDOG] exiting now (code 70).")
                # os._exit, not sys.exit and not a graceful shutdown: a clean
                # stop asks the worker threads to finish, and the worker
                # threads are precisely what is stuck. Flush first, because
                # _exit does not.
                for handler in logging.getLogger().handlers:
                    try:
                        handler.flush()
                    except Exception:
                        pass
                os._exit(70)
        time.sleep(interval)


def start(port: int) -> threading.Thread | None:
    """
    Start watching, if configuration allows it. Returns the thread, or None.

    A daemon thread so it can never hold the process open by itself.
    """
    from app.config import get_settings

    settings = get_settings()
    if not settings.WATCHDOG_ENABLED:
        logger.warning("[WATCHDOG] disabled by configuration.")
        return None
    if not settings.is_production:
        # Nothing should be killing a test run or a development server.
        logger.info("[WATCHDOG] not production; standing down.")
        return None

    url = f"http://127.0.0.1:{port}{PROBE_PATH}"
    thread = threading.Thread(
        target=_run,
        args=(
            url,
            float(settings.WATCHDOG_INTERVAL_SECONDS),
            float(settings.WATCHDOG_TIMEOUT_SECONDS),
            int(settings.WATCHDOG_FAILURES_BEFORE_EXIT),
            float(settings.WATCHDOG_GRACE_SECONDS),
        ),
        name="watchdog",
        daemon=True,
    )
    thread.start()
    return thread
