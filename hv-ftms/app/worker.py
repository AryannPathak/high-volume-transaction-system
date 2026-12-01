"""Background worker (Kafka consumer):  python -m app.worker

* transfer.requested  -> posts the accepted transfer (async mode)
* transfer.completed / failed / reversed -> maintains the daily reporting read model

Every event is processed exactly once in effect: the event_id is inserted into
processed_events in the SAME transaction as the effects, so redelivery is a no-op.
Events that keep failing are moved to the dead_letters table for review.
"""
from __future__ import annotations

import json
import logging
from decimal import Decimal

from prometheus_client import start_http_server
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import ledger, metrics
from .ai import service as ai_service
from .config import get_settings
from .database import SessionLocal
from .models import DailyStat, DeadLetter, ProcessedEvent

log = logging.getLogger("worker")


def _stat_for(db: Session, event: dict) -> DailyStat:
    day = event["occurred_at"][:10]
    stat = db.get(DailyStat, day, with_for_update=True, populate_existing=True)
    if stat is None:
        stat = DailyStat(day=day, completed_count=0, failed_count=0, reversed_count=0, orders_count=0, volume=Decimal("0.00"))
        db.add(stat)
        db.flush()  # a racing insert raises IntegrityError -> whole attempt is retried
    return stat


def _on_requested(db: Session, event: dict) -> None:
    ledger.post_transfer(db, event["transfer_id"], actor="worker")
    db.commit()
    ai_service.score_in_background(event["transfer_id"])  # own session, never raises; the payment is already committed


def _on_completed(db: Session, event: dict) -> None:
    stat = _stat_for(db, event)
    stat.completed_count += 1
    stat.volume = stat.volume + Decimal(event["amount"])


def _on_failed(db: Session, event: dict) -> None:
    _stat_for(db, event).failed_count += 1


def _on_reversed(db: Session, event: dict) -> None:
    _stat_for(db, event).reversed_count += 1


def _on_order_paid(db: Session, event: dict) -> None:
    _stat_for(db, event).orders_count += 1


HANDLERS = {
    "order.paid": _on_order_paid,
    "transfer.requested": _on_requested,
    "transfer.completed": _on_completed,
    "transfer.failed": _on_failed,
    "transfer.reversed": _on_reversed,
}


def process_event(db: Session, event: dict) -> str:
    """Apply one event atomically. Returns 'processed', 'duplicate' or 'ignored'."""
    handler = HANDLERS.get(event.get("type"))
    if handler is None:
        return "ignored"
    try:
        db.add(ProcessedEvent(event_id=event["event_id"]))
        db.flush()
    except IntegrityError:
        db.rollback()
        return "duplicate"
    handler(db, event)
    db.commit()
    return "processed"


def handle_message(db: Session, raw: str) -> str:
    """Process with bounded retries; poison/failed events are isolated in dead_letters."""
    attempts = get_settings().consumer_max_attempts
    try:
        event = json.loads(raw)
        event["event_id"], event["type"]  # noqa: B018 - shape check
    except Exception as exc:
        _dead_letter(db, None, raw, f"unparseable event: {exc}")
        return "dead"

    last_error = ""
    for _ in range(attempts):
        try:
            result = process_event(db, event)
            metrics.CONSUMER_EVENTS.labels(result).inc()
            return result
        except Exception as exc:  # noqa: BLE001 - any handler failure is retried then isolated
            db.rollback()
            last_error = f"{type(exc).__name__}: {exc}"
    _dead_letter(db, event.get("event_id"), raw, last_error)
    return "dead"


def _dead_letter(db: Session, event_id: str | None, raw: str, error: str) -> None:
    db.add(DeadLetter(event_id=event_id, payload=raw[:4000], error=error[:1000]))
    db.commit()
    metrics.DEAD_LETTERS.inc()
    metrics.CONSUMER_EVENTS.labels("dead").inc()
    log.error("event moved to dead-letter table: %s", error)


def main() -> None:  # pragma: no cover - long-running loop
    from confluent_kafka import Consumer

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    s = get_settings()
    start_http_server(9102)
    consumer = Consumer(
        {
            "bootstrap.servers": s.kafka_bootstrap,
            "group.id": s.kafka_group,
            "enable.auto.commit": False,  # commit offsets only after the DB transaction succeeded
            "auto.offset.reset": "earliest",
        }
    )
    consumer.subscribe([s.kafka_topic])
    log.info("worker started, topic=%s group=%s", s.kafka_topic, s.kafka_group)
    try:
        while True:
            msg = consumer.poll(1.0)
            if msg is None:
                continue
            if msg.error():
                log.warning("kafka error: %s", msg.error())
                continue
            with SessionLocal() as db:
                handle_message(db, msg.value().decode("utf-8", "replace"))
            consumer.commit(message=msg, asynchronous=False)
    finally:
        consumer.close()


if __name__ == "__main__":  # pragma: no cover
    main()
