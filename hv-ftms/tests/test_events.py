import json

from sqlalchemy import select

from app import worker
from app.bus import MemoryBus
from app.models import DailyStat, DeadLetter, OutboxEvent, ProcessedEvent, Transfer
from app.publisher import publish_batch


def test_outbox_written_with_transfer_and_published(make_user, db):
    a, b = make_user(), make_user()
    ref = a.transfer(b.account, "10.00").json()["reference"]
    pending = db.scalars(select(OutboxEvent).where(OutboxEvent.published_at.is_(None))).all()
    assert any(json.loads(e.payload)["reference"] == ref for e in pending)

    bus = MemoryBus()
    n = publish_batch(db, bus)
    assert n == len(pending) > 0
    assert len(bus.messages) == n
    assert db.scalars(select(OutboxEvent).where(OutboxEvent.published_at.is_(None))).all() == []
    assert publish_batch(db, bus) == 0  # nothing left


def test_consumer_is_idempotent(make_user, db):
    a, b = make_user(), make_user()
    a.transfer(b.account, "40.00")
    events = [json.loads(e.payload) for e in db.scalars(select(OutboxEvent).order_by(OutboxEvent.seq))]
    completed = [e for e in events if e["type"] == "transfer.completed"]
    assert completed

    for e in completed:
        assert worker.process_event(db, e) == "processed"
    for e in completed:  # redelivery of the same events (at-least-once)
        assert worker.process_event(db, e) == "duplicate"

    stat = db.scalars(select(DailyStat)).one()
    assert stat.completed_count == len(completed)
    assert len(db.scalars(select(ProcessedEvent)).all()) == len(completed)


def test_async_transfer_is_accepted_then_posted_by_worker(make_user, db):
    a, b = make_user(), make_user()
    r = a.transfer(b.account, "75.00", mode="async")
    assert r.status_code == 202 and r.json()["status"] == "PENDING"
    assert a.balance() == "10000.00"  # not posted yet, but already persisted

    req = [json.loads(e.payload) for e in db.scalars(select(OutboxEvent)) if json.loads(e.payload)["type"] == "transfer.requested"]
    assert len(req) == 1
    assert worker.handle_message(db, json.dumps(req[0])) == "processed"
    assert worker.handle_message(db, json.dumps(req[0])) == "duplicate"  # redelivered

    done = a.client.get(f"/api/transfers/{r.json()['reference']}", headers=a.headers).json()
    assert done["status"] == "COMPLETED"
    assert a.balance() == "9925.00" and b.balance() == "10075.00"


def test_poison_and_failing_events_go_to_dead_letters(db, monkeypatch):
    assert worker.handle_message(db, "not json") == "dead"

    def boom(_db, _event):
        raise RuntimeError("handler exploded")

    monkeypatch.setitem(worker.HANDLERS, "transfer.completed", boom)
    event = {"event_id": "11111111-1111-1111-1111-111111111111", "type": "transfer.completed", "amount": "1.00", "occurred_at": "2026-01-01T00:00:00+00:00"}
    assert worker.handle_message(db, json.dumps(event)) == "dead"
    rows = db.scalars(select(DeadLetter)).all()
    assert len(rows) == 2 and "handler exploded" in rows[1].error
    # the failed attempt must not leave a ProcessedEvent behind, so it can be replayed after a fix
    assert db.get(ProcessedEvent, event["event_id"]) is None


def test_unknown_event_types_are_ignored(db):
    assert worker.process_event(db, {"event_id": "x", "type": "something.else"}) == "ignored"
    assert db.scalars(select(Transfer)).all() is not None
