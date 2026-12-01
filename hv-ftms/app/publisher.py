"""Outbox publisher process:  python -m app.publisher

Reads unpublished outbox rows (in commit order) and publishes them to Kafka.
Delivery is at-least-once: a crash between publish and marking the row as published
re-sends the event, and consumers de-duplicate by event_id.
"""
from __future__ import annotations

import logging
import time

from prometheus_client import start_http_server
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import metrics
from .bus import Bus, ensure_topic, get_bus
from .config import get_settings
from .database import SessionLocal
from .models import OutboxEvent, utcnow

log = logging.getLogger("publisher")


def publish_batch(db: Session, bus: Bus, batch_size: int | None = None) -> int:
    s = get_settings()
    batch_size = batch_size or s.outbox_batch_size
    rows = db.scalars(
        select(OutboxEvent)
        .where(OutboxEvent.published_at.is_(None))
        .order_by(OutboxEvent.seq)
        .limit(batch_size)
        .with_for_update(skip_locked=True)  # several publishers can run side by side
    ).all()
    if not rows:
        db.rollback()
        return 0
    try:
        for row in rows:
            bus.publish(s.kafka_topic, row.key, row.payload)
        bus.flush()
    except Exception:
        db.rollback()
        raise
    now = utcnow()
    for row in rows:
        row.published_at = now
        row.attempts += 1
    db.commit()
    metrics.OUTBOX_PUBLISHED.inc(len(rows))
    return len(rows)


def main() -> None:  # pragma: no cover - long-running loop
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    s = get_settings()
    start_http_server(9101)
    ensure_topic()
    bus = get_bus()
    log.info("outbox publisher started (batch=%s)", s.outbox_batch_size)
    while True:
        try:
            with SessionLocal() as db:
                n = publish_batch(db, bus)
            if n == 0:
                time.sleep(s.outbox_poll_seconds)
        except Exception as exc:
            log.error("publish failed, will retry: %s", exc)
            time.sleep(2)


if __name__ == "__main__":  # pragma: no cover
    main()
