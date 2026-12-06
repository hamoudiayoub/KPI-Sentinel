"""Small Kafka helpers for the integration tests: read a topic from a known position."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from confluent_kafka import Consumer, TopicPartition


@dataclass(frozen=True)
class Record:
    partition: int
    offset: int
    timestamp_ms: int
    key: dict | None
    value: dict | None  # None for a tombstone


def _consumer(bootstrap: str) -> Consumer:
    return Consumer(
        {
            "bootstrap.servers": bootstrap,
            "group.id": f"test-{uuid.uuid4().hex}",
            # The brokers advertise localhost, which Windows resolves to ::1 first; Docker
            # Desktop does not forward IPv6, so each connection would stall before falling back.
            "broker.address.family": "v4",
            "enable.auto.commit": False,
            "auto.offset.reset": "earliest",
        }
    )


def end_positions(bootstrap: str, topic: str) -> list[TopicPartition]:
    """The current end offset of every partition of `topic`."""
    consumer = _consumer(bootstrap)
    try:
        partitions = consumer.list_topics(topic, timeout=10).topics[topic].partitions
        positions = []
        for partition in sorted(partitions):
            _, high = consumer.get_watermark_offsets(TopicPartition(topic, partition), timeout=10)
            positions.append(TopicPartition(topic, partition, high))
        return positions
    finally:
        consumer.close()


def message_count(bootstrap: str, topic: str) -> int:
    consumer = _consumer(bootstrap)
    try:
        partitions = consumer.list_topics(topic, timeout=10).topics[topic].partitions
        total = 0
        for partition in partitions:
            low, high = consumer.get_watermark_offsets(TopicPartition(topic, partition), timeout=10)
            total += high - low
        return total
    finally:
        consumer.close()


def _decode(raw: bytes | None) -> dict | None:
    return None if raw is None else json.loads(raw)


def read(
    bootstrap: str,
    positions: list[TopicPartition],
    until: Callable[[list[Record]], bool],
    timeout_s: float = 30,
) -> list[Record]:
    """Reads from `positions` until `until(records)` holds or the timeout expires."""
    consumer = _consumer(bootstrap)
    records: list[Record] = []
    try:
        consumer.assign(positions)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline and not until(records):
            message = consumer.poll(0.5)
            if message is None or message.error():
                continue
            records.append(
                Record(
                    partition=message.partition(),
                    offset=message.offset(),
                    timestamp_ms=message.timestamp()[1],
                    key=_decode(message.key()),
                    value=_decode(message.value()),
                )
            )
        return records
    finally:
        consumer.close()
