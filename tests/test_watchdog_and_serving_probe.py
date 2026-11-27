"""
Something must notice when this process is up but answering nothing.

On 2026-11-26 nothing did. The service was up, Railway reported SUCCESS, memory
and CPU looked fine, and no request was answered for eighteen hours. These
tests cover the two halves of the answer: a probe that can actually detect it,
and a watchdog conservative enough to be trusted with ending the process.
"""
import inspect
import logging

import pytest

from app.api.routes import health as health_routes
from app.core import watchdog


class Stop(Exception):
    """Stands in for os._exit so a test can observe the decision to exit."""


# ── The probe route ──────────────────────────────────────────────────────


def test_the_probe_answers(client):
    r = client.get(watchdog.PROBE_PATH)
    assert r.status_code == 200
    assert r.json() == {"serving": True}


def test_the_probe_route_must_be_synchronous():
    """
    The whole point, and the easiest thing to undo by accident.

    Starlette runs `async def` handlers on the event loop and `def` handlers in
    a worker threadpool. The outage exhausted the threadpool: the loop stayed
    responsive the entire time. So an async probe would have answered happily
    all through the eighteen hours and reported the service healthy.

    If someone makes this route async, the watchdog goes blind and this test is
    the only thing that will say so.
    """
    endpoint = None
    for route in health_routes.router.routes:
        if getattr(route, "path", None) == watchdog.PROBE_PATH:
            endpoint = route.endpoint
    assert endpoint is not None, f"{watchdog.PROBE_PATH} is not registered"
    assert not inspect.iscoroutinefunction(endpoint), (
        "the probe must be a plain `def` so it needs a worker thread to answer; "
        "as `async def` it answers from the event loop and cannot detect the "
        "threadpool exhaustion it exists to detect"
    )


def test_the_probe_has_no_dependencies():
    """It must not be able to fail because something else is down."""
    for route in health_routes.router.routes:
        if getattr(route, "path", None) == watchdog.PROBE_PATH:
            signature = inspect.signature(route.endpoint)
            assert not signature.parameters, (
                "the probe takes arguments, which means dependencies, which "
                f"means it can fail for reasons other than a wedge: {signature}"
            )


# ── /health has to disagree with itself out loud ─────────────────────────


def test_health_is_200_when_the_database_answers(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["database"] == "ok"


def test_health_is_503_when_the_database_does_not_answer(client, monkeypatch):
    """
    It used to answer 200 whatever it found, so a monitor keying on the status
    code saw a green tick while the shop was unreachable.
    """
    from sqlalchemy.orm import Session

    def explode(self, *a, **kw):
        raise RuntimeError("database is unreachable")

    monkeypatch.setattr(Session, "execute", explode)

    r = client.get("/health")
    assert r.status_code == 503
    body = r.json()
    assert body["healthy"] is False
    assert body["database"] == "error"


def test_health_stays_200_when_only_redis_is_down(client, monkeypatch):
    """
    Redis is best-effort everywhere here, so it must not be able to fail a
    deploy or trip a restart. It is reported, not counted.
    """
    monkeypatch.setattr(
        health_routes, "redis_client",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("no redis")),
    )
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["redis"] == "error"


# ── The watchdog's judgement ─────────────────────────────────────────────


@pytest.fixture
def quiet_watchdog(monkeypatch):
    """Run the loop with no real sleeping and no real exiting."""
    monkeypatch.setattr(watchdog.os, "_exit", lambda code: (_ for _ in ()).throw(Stop(code)))

    calls = {"sleeps": 0}

    def fake_sleep(_seconds):
        calls["sleeps"] += 1
        # Stop a test from looping for ever when no exit is expected.
        if calls["sleeps"] > 40:
            raise Stop("never exited")

    monkeypatch.setattr(watchdog.time, "sleep", fake_sleep)
    return calls


def test_it_ends_the_process_after_enough_failures_in_a_row(quiet_watchdog, monkeypatch):
    answers = [True] + [False] * 10          # arm it, then stop answering
    monkeypatch.setattr(watchdog, "_probe", lambda *a, **kw: answers.pop(0) if answers else False)
    monkeypatch.setattr(watchdog, "_diagnostic_snapshot", lambda: None)

    with pytest.raises(Stop) as caught:
        watchdog._run("http://127.0.0.1:8000/health/serving",
                      interval=0, timeout=0, allowed_failures=3, grace=0)

    assert caught.value.args[0] == 70, "should exit non-zero so the platform restarts it"


def test_it_does_nothing_until_a_probe_has_succeeded_once(quiet_watchdog, monkeypatch):
    """
    A watchdog that cannot see the server must not conclude the server is
    broken. Wrong port, missing httpx, a route that never registered — acting
    on any of those turns a watchdog bug into a restart loop, which is worse
    than the fault it guards against.
    """
    monkeypatch.setattr(watchdog, "_probe", lambda *a, **kw: False)
    exited = []
    monkeypatch.setattr(watchdog, "_diagnostic_snapshot", lambda: exited.append("diag"))

    with pytest.raises(Stop) as caught:
        watchdog._run("http://127.0.0.1:9999/health/serving",
                      interval=0, timeout=0, allowed_failures=3, grace=0)

    # It only stopped because the fixture cut the loop off, never because the
    # watchdog decided to act.
    assert caught.value.args[0] == "never exited"
    assert exited == [], "it must not even collect diagnosis while unarmed"


def test_a_recovery_resets_the_count(quiet_watchdog, monkeypatch):
    """Two failures, a success, then two more must not add up to three."""
    answers = [True, False, False, True, False, False, True] + [True] * 40
    monkeypatch.setattr(watchdog, "_probe", lambda *a, **kw: answers.pop(0) if answers else True)
    monkeypatch.setattr(watchdog, "_diagnostic_snapshot", lambda: None)

    with pytest.raises(Stop) as caught:
        watchdog._run("http://127.0.0.1:8000/health/serving",
                      interval=0, timeout=0, allowed_failures=3, grace=0)

    assert caught.value.args[0] == "never exited", "a recovery should clear the streak"


def test_it_stands_down_outside_production(monkeypatch):
    """Nothing should be killing a test run or a development server."""
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(type(settings), "is_production", property(lambda self: False))
    assert watchdog.start(port=8000) is None


def test_it_can_be_turned_off(monkeypatch):
    from app.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "WATCHDOG_ENABLED", False)
    assert watchdog.start(port=8000) is None


def test_the_defaults_are_slow_to_act():
    """
    A trigger-happy watchdog is worse than the bug. Assert the shipped
    defaults give a server at least a minute and a half of grace before
    anything drastic.
    """
    from app.config import get_settings

    s = get_settings()
    worst_case = s.WATCHDOG_FAILURES_BEFORE_EXIT * (
        s.WATCHDOG_INTERVAL_SECONDS + s.WATCHDOG_TIMEOUT_SECONDS
    )
    assert worst_case >= 90, f"only {worst_case}s of unresponsiveness before exiting"
    assert s.WATCHDOG_FAILURES_BEFORE_EXIT >= 2, "one bad probe must not be enough"
    assert s.WATCHDOG_GRACE_SECONDS >= 60, "a booting app needs room"


# ── Saying so out loud ───────────────────────────────────────────────────


def _level_of(caplog, fragment: str) -> int:
    hits = [r for r in caplog.records if fragment in r.getMessage()]
    assert hits, f"nothing was logged containing {fragment!r}"
    return hits[0].levelno


def test_the_watchdog_says_out_loud_that_it_is_watching(quiet_watchdog, monkeypatch,
                                                        caplog):
    """
    "Is my protection on?" has to be answerable from the log.

    Production filters app-logger INFO, so on the first deploy the only way to
    show the watchdog had started was to pick its loopback requests out of the
    access log. These two lines are the ones that say it began and that it is
    armed, so they are logged at a level production actually prints.
    """
    monkeypatch.setattr(watchdog, "_probe", lambda *a, **kw: True)

    with caplog.at_level(logging.INFO, logger=watchdog.logger.name):
        with pytest.raises(Stop):          # the fixture cuts the loop off
            watchdog._run("http://127.0.0.1:8000/health/serving",
                          interval=0, timeout=0, allowed_failures=3, grace=0)

    assert _level_of(caplog, "watching http://") >= logging.WARNING
    assert _level_of(caplog, "now armed") >= logging.WARNING


def test_being_switched_off_is_not_whispered(monkeypatch, caplog):
    """The log should show that the shop is running without this protection."""
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "WATCHDOG_ENABLED", False)

    with caplog.at_level(logging.INFO, logger=watchdog.logger.name):
        assert watchdog.start(port=8000) is None

    assert _level_of(caplog, "disabled by configuration") >= logging.WARNING
