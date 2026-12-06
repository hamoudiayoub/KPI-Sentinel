"""Checks that every line of an order lands in the same Kafka partition as the order.

Takes the most recent orders created in atlas.erp.orders, finds their lines in
atlas.erp.order_lines, and compares partitions. Only events produced with the current
routing count: pass --since to skip events produced before a routing change.

    uv run python infra/kafka/tests/check_partitioning.py --orders 1000
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime

from confluent_kafka import Consumer, TopicPartition

ORDERS = "atlas.erp.orders"
LINES = "atlas.erp.order_lines"


@dataclass(frozen=True)
class Result:
    orders: int
    lines: int
    misplaced: list[tuple[str, int, int]]  # (order id, order partition, line partition)


def tail(bootstrap: str, topic: str, window: int, since_ms: int) -> list[tuple[int, dict]]:
    """Creation events from the last `window` messages of each partition: (partition, value).

    With `since_ms`, reading starts at the first message produced since then, if later.
    """
    consumer = Consumer(
        {
            "bootstrap.servers": bootstrap,
            "group.id": f"partition-check-{uuid.uuid4().hex}",
            "broker.address.family": "v4",  # localhost is ::1 first on Windows
            "enable.auto.commit": False,
        }
    )
    try:
        partitions = consumer.list_topics(topic, timeout=10).topics[topic].partitions
        since = {
            found.partition: found.offset
            for found in consumer.offsets_for_times(
                [TopicPartition(topic, p, since_ms) for p in partitions], timeout=10
            )
        }
        positions, ends = [], {}
        for partition in partitions:
            low, high = consumer.get_watermark_offsets(TopicPartition(topic, partition), timeout=10)
            first_since = high if since[partition] < 0 else since[partition]  # -1: none since
            start = max(low, high - window, first_since)
            positions.append(TopicPartition(topic, partition, start))
            ends[partition] = high
        consumer.assign(positions)
        remaining = {p.partition for p in positions if p.offset < ends[p.partition]}
        events = []
        while remaining:
            message = consumer.poll(5)
            if message is None:
                break
            if message.error():
                continue
            if message.offset() >= ends[message.partition()] - 1:
                remaining.discard(message.partition())
            if message.value() is None:
                continue
            value = json.loads(message.value())
            if value.get("op") == "c" and value["source"]["ts_ms"] >= since_ms:
                events.append((message.partition(), value))
        return events
    finally:
        consumer.close()


def check(bootstrap: str, orders: int, window: int, since_ms: int) -> Result:
    created = tail(bootstrap, ORDERS, window, since_ms)
    created.sort(key=lambda e: e[1]["source"]["ts_ms"])
    order_partition = {value["after"]["id"]: partition for partition, value in created[-orders:]}
    lines = [
        (partition, value["after"]["order_id"])
        for partition, value in tail(bootstrap, LINES, window * 10, since_ms)
        if value["after"]["order_id"] in order_partition
    ]
    misplaced = [
        (order_id, order_partition[order_id], partition)
        for partition, order_id in lines
        if partition != order_partition[order_id]
    ]
    with_lines = {order_id for _, order_id in lines}
    return Result(orders=len(with_lines), lines=len(lines), misplaced=misplaced)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--orders", type=int, default=1000, help="number of recent orders")
    parser.add_argument("--bootstrap", default="localhost:9092,localhost:9094,localhost:9096")
    parser.add_argument("--window", type=int, default=20000, help="messages read per partition")
    parser.add_argument("--since", help="ignore events committed before this ISO time")
    args = parser.parse_args()
    since_ms = int(datetime.fromisoformat(args.since).timestamp() * 1000) if args.since else 0

    result = check(args.bootstrap, args.orders, args.window, since_ms)
    print(f"{result.orders} orders, {result.lines} lines, {len(result.misplaced)} misplaced")
    for order_id, expected, actual in result.misplaced[:10]:
        print(f"  order {order_id}: order in partition {expected}, line in partition {actual}")
    if result.orders < args.orders:
        print(
            f"only {result.orders} orders with lines found; expected {args.orders}", file=sys.stderr
        )
        return 1
    return 1 if result.misplaced else 0


if __name__ == "__main__":
    sys.exit(main())
