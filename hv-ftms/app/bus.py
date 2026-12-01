"""Message bus abstraction: Kafka in production, in-memory for tests/demos without Kafka."""
from __future__ import annotations

import logging
from typing import Protocol

from .config import get_settings

log = logging.getLogger("bus")


class Bus(Protocol):
    def publish(self, topic: str, key: str, value: str) -> None: ...
    def flush(self) -> None: ...


class MemoryBus:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str, str]] = []

    def publish(self, topic: str, key: str, value: str) -> None:
        self.messages.append((topic, key, value))

    def flush(self) -> None:
        pass


class NullBus(MemoryBus):
    def publish(self, topic: str, key: str, value: str) -> None:
        pass


class KafkaBus:
    """Idempotent, acks=all producer. flush() raises if any message was not delivered."""

    def __init__(self, bootstrap: str) -> None:
        from confluent_kafka import Producer

        self._producer = Producer(
            {
                "bootstrap.servers": bootstrap,
                "enable.idempotence": True,
                "acks": "all",
                "linger.ms": 5,
                "compression.type": "lz4",
            }
        )
        self._errors: list[str] = []

    def _on_delivery(self, err, _msg) -> None:
        if err is not None:
            self._errors.append(str(err))

    def publish(self, topic: str, key: str, value: str) -> None:
        self._producer.produce(topic, key=key.encode(), value=value.encode(), on_delivery=self._on_delivery)
        self._producer.poll(0)

    def flush(self) -> None:
        remaining = self._producer.flush(30)
        errors, self._errors = self._errors, []
        if errors or remaining:
            raise RuntimeError(f"Kafka delivery failed: {errors[:1] or f'{remaining} messages undelivered'}")


def ensure_topic() -> None:
    """Create the topic if missing (best effort)."""
    s = get_settings()
    try:
        from confluent_kafka.admin import AdminClient, NewTopic

        admin = AdminClient({"bootstrap.servers": s.kafka_bootstrap})
        futures = admin.create_topics([NewTopic(s.kafka_topic, num_partitions=s.kafka_partitions, replication_factor=1)])
        for fut in futures.values():
            try:
                fut.result(10)
            except Exception as exc:  # already exists is fine
                log.info("topic create: %s", exc)
    except Exception as exc:  # pragma: no cover
        log.warning("could not ensure topic: %s", exc)


def get_bus() -> Bus:
    s = get_settings()
    if s.bus_backend == "kafka":
        return KafkaBus(s.kafka_bootstrap)
    if s.bus_backend == "memory":
        return MemoryBus()
    return NullBus()
