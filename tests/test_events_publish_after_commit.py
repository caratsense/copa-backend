"""
An event reaches Redis after its row is durable, and never before.

`emit_event` used to push to Redis between its own `db.flush()` and the
caller's commit. Two things were wrong with that, and the first one took the
shop down:

  1. Callers of emit_event hold open transactions, several of them holding
     SELECT ... FOR UPDATE on an order. A network call there is a network call
     with a row lock held. On 2026-11-26 the push never returned, so the
     commit was never reached, the lock was never released, and nothing was
     served for eighteen hours.

  2. Pushing before the commit announced events for rows a rollback then
     erased — consumers told about state changes that never happened.

The push now runs on the session's after_commit, and is dropped on rollback.
"""
import json

import pytest

from app.models.event import OrderEvent
from app.services import event_service


class Recorder:
    """A stand-in Redis that remembers what was pushed, and when."""

    def __init__(self):
        self.pushed: list[dict] = []
        self._staged: list[dict] = []

    # pipeline protocol, as emit_event uses it
    def pipeline(self):
        self._staged = []
        return self

    def lpush(self, _key, message):
        self._staged.append(json.loads(message))
        return self

    def ltrim(self, *a):
        return self

    def expire(self, *a):
        return self

    def execute(self):
        self.pushed.extend(self._staged)
        self._staged = []
        return []


@pytest.fixture
def recorder(monkeypatch):
    r = Recorder()
    monkeypatch.setattr(event_service, "_get_redis", lambda: r)
    return r


def test_nothing_is_published_before_the_commit(db, recorder):
    """The whole point: no network call while the caller's transaction is open."""
    event_service.emit_event(db, order_id=1, event_type="BEFORE_COMMIT", payload={})

    assert recorder.pushed == [], (
        "an event was pushed while the transaction was still open; that is a "
        "network call with the caller's locks held"
    )


def test_it_is_published_once_the_commit_lands(db, recorder):
    event_service.emit_event(db, order_id=1, event_type="AFTER_COMMIT",
                             payload={"k": "v"})
    db.commit()

    assert len(recorder.pushed) == 1
    message = recorder.pushed[0]
    assert message["event_type"] == "AFTER_COMMIT"
    assert message["order_id"] == 1
    assert message["payload"] == {"k": "v"}
    assert message["event_id"] is not None


def test_a_rolled_back_event_is_never_announced(db, recorder):
    """
    It never happened, so nobody is told it did. Before this, a rollback left
    a published event pointing at a row that no longer existed.
    """
    event_service.emit_event(db, order_id=1, event_type="ROLLED_BACK", payload={})
    db.rollback()

    assert recorder.pushed == []
    assert db.query(OrderEvent).filter(
        OrderEvent.event_type == "ROLLED_BACK").count() == 0

    # And the discarded message must not surface on some later commit.
    event_service.emit_event(db, order_id=1, event_type="LATER", payload={})
    db.commit()
    assert [m["event_type"] for m in recorder.pushed] == ["LATER"]


def test_several_events_in_one_transaction_go_together(db, recorder):
    for n in range(3):
        event_service.emit_event(db, order_id=1, event_type=f"BATCH_{n}", payload={})
    assert recorder.pushed == []

    db.commit()
    assert [m["event_type"] for m in recorder.pushed] == ["BATCH_0", "BATCH_1", "BATCH_2"]


def test_the_row_is_written_even_if_publishing_fails(db, monkeypatch):
    """
    The database row is the source of truth and must survive a Redis that is
    down, timing out, or gone.
    """
    class Broken:
        def pipeline(self):
            raise TimeoutError("Timeout reading from socket")

    monkeypatch.setattr(event_service, "_get_redis", lambda: Broken())

    event_service.emit_event(db, order_id=1, event_type="REDIS_DEAD", payload={})
    db.commit()          # must not raise

    assert db.query(OrderEvent).filter(
        OrderEvent.event_type == "REDIS_DEAD").count() == 1


def test_a_failed_publish_does_not_strand_messages_for_the_next_commit(db, monkeypatch):
    """A push that failed is gone, not retried against an unrelated commit."""
    class Broken:
        def pipeline(self):
            raise TimeoutError("nope")

    monkeypatch.setattr(event_service, "_get_redis", lambda: Broken())
    event_service.emit_event(db, order_id=1, event_type="LOST", payload={})
    db.commit()

    recorder = Recorder()
    monkeypatch.setattr(event_service, "_get_redis", lambda: recorder)
    event_service.emit_event(db, order_id=1, event_type="FRESH", payload={})
    db.commit()

    assert [m["event_type"] for m in recorder.pushed] == ["FRESH"]
