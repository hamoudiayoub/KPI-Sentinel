"""Injects a pipeline_fault scenario into the CDC pipeline while the live stream runs.

A pipeline fault is not a business event, so the generator never causes it: this script acts
on the pipeline when the simulated clock reaches the instance's window.

- pause: pauses the ERP connector for the window, then resumes it. Debezium then reads the
  replication slot from where it stopped, so the changes arrive late and none is lost.
- duplicates: notes the end of the table's topic when the window opens and, when it closes,
  produces every message written in between a second time, in the same partition, like a
  producer that retried a whole batch.

Usage, with the core stack and the live stream running, and SENTINEL_GEN_DB_* pointing to the
ERP (the variables of `sentinel-gen` on the host):

    make pipeline-fault SCENARIO=evaluation/scenarios/instances/pipeline_fault-01.json

CONNECT_URL (default http://localhost:8083) and KAFKA_BOOTSTRAP (default the three host
listeners) locate the pipeline.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Protocol

from confluent_kafka import Consumer, KafkaException, Producer, TopicPartition

from sentinel_gen import db
from sentinel_gen.calendar import load_calendar
from sentinel_gen.demand import HOUR, epoch
from sentinel_gen.settings import Settings
from sentinel_gen.simstate import read_clock

CONNECTOR = "atlas-erp"
DEFAULT_CONNECT_URL = "http://localhost:8083"
DEFAULT_BOOTSTRAP = "localhost:9092,localhost:9094,localhost:9096"
POLL_SECONDS = 5.0


def client_config(bootstrap: str) -> dict[str, str]:
    # The brokers advertise localhost, which Windows resolves to ::1 first; Docker Desktop
    # does not forward IPv6, so each connection would stall before falling back to IPv4.
    return {"bootstrap.servers": bootstrap, "broker.address.family": "v4"}


class Pipeline(Protocol):
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def end_offsets(self, topic: str) -> dict[int, int]: ...
    def duplicate(self, topic: str, since: dict[int, int], until: dict[int, int]) -> int: ...


class CdcPipeline:
    """The ERP connector and the Kafka cluster of the local stack."""

    def __init__(self, connect_url: str, bootstrap: str, connector: str = CONNECTOR) -> None:
        if not connect_url.startswith(("http://", "https://")):
            raise ValueError(f"CONNECT_URL must be an http(s) URL, not {connect_url!r}")
        self.connect_url = connect_url.rstrip("/")
        self.bootstrap = bootstrap
        self.connector = connector

    def _call(self, method: str, path: str) -> dict:
        # The scheme is checked in __init__: only http(s) reaches urlopen.
        url = f"{self.connect_url}/connectors/{self.connector}{path}"
        request = urllib.request.Request(url, method=method)  # noqa: S310
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            body = response.read()
        return json.loads(body) if body else {}

    def state(self) -> str:
        return self._call("GET", "/status")["connector"]["state"]

    def pause(self) -> None:
        self._call("PUT", "/pause")

    def resume(self) -> None:
        self._call("PUT", "/resume")

    def end_offsets(self, topic: str) -> dict[int, int]:
        consumer = Consumer(client_config(self.bootstrap) | {"group.id": "pipeline-fault"})
        try:
            partitions = consumer.list_topics(topic, timeout=10).topics[topic].partitions
            return {
                p: consumer.get_watermark_offsets(TopicPartition(topic, p), timeout=10)[1]
                for p in sorted(partitions)
            }
        finally:
            consumer.close()

    def duplicate(self, topic: str, since: dict[int, int], until: dict[int, int]) -> int:
        """Produces again every message of `topic` in [since, until), partition by partition."""
        pending = {p: until[p] for p in until if until[p] > since.get(p, until[p])}
        if not pending:
            return 0
        consumer = Consumer(
            client_config(self.bootstrap)
            | {"group.id": "pipeline-fault", "enable.auto.commit": False}
        )
        producer = Producer(client_config(self.bootstrap) | {"linger.ms": 50})
        copied = 0
        try:
            consumer.assign([TopicPartition(topic, p, since[p]) for p in pending])
            deadline = time.monotonic() + 300
            while pending and time.monotonic() < deadline:
                message = consumer.poll(1.0)
                if message is None:
                    continue
                if message.error():
                    raise KafkaException(message.error())
                partition = message.partition()
                if partition not in pending or message.offset() >= pending[partition]:
                    continue
                producer.produce(
                    topic,
                    key=message.key(),
                    value=message.value(),
                    partition=partition,
                    headers=message.headers(),
                )
                producer.poll(0)
                copied += 1
                if message.offset() + 1 >= pending[partition]:
                    del pending[partition]
            if pending:
                raise TimeoutError(f"could not read back {topic} partitions {sorted(pending)}")
        finally:
            consumer.close()
            if producer.flush(30):
                raise RuntimeError("some duplicates were not delivered")
        return copied


def window_bounds(window: dict[str, str]) -> tuple[int, int]:
    """Epoch seconds of the window's local midnights, with the generator's calendar."""
    calendar = load_calendar()

    def midnight(day: date) -> int:
        return epoch(day) - calendar.utc_offset(day) * HOUR

    return midnight(date.fromisoformat(window["start"])), midnight(
        date.fromisoformat(window["end"])
    )


def wait_until(
    target: int, clock: Callable[[], int], sleep: Callable[[float], None] = time.sleep
) -> None:
    """Blocks until the simulated clock reaches `target`."""
    while clock() < target:
        sleep(POLL_SECONDS)


def run(
    instance: dict,
    pipeline: Pipeline,
    clock: Callable[[], int],
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = print,
) -> None:
    if instance["type"] != "pipeline_fault":
        raise ValueError(f"{instance['id']} is a {instance['type']}, not a pipeline_fault")
    start, end = window_bounds(instance["window"])
    if clock() >= end:
        raise ValueError(f"{instance['id']}: the simulated clock is already past its window")
    mode, topic = instance["parameters"]["mode"], f"atlas.erp.{instance['scope']['table']}"
    log(f"{instance['id']}: waiting for {instance['window']['start']} ({mode})")
    wait_until(start, clock, sleep)
    if mode == "pause":
        pipeline.pause()
        log(f"{instance['id']}: connector paused")
        try:
            wait_until(end, clock, sleep)
        finally:
            pipeline.resume()
        log(f"{instance['id']}: connector resumed")
    else:
        since = pipeline.end_offsets(topic)
        wait_until(end, clock, sleep)
        copied = pipeline.duplicate(topic, since, pipeline.end_offsets(topic))
        log(f"{instance['id']}: {copied} messages of {topic} delivered twice")


def main(path: str) -> None:
    instance = json.loads(Path(path).read_text(encoding="utf-8"))
    pipeline = CdcPipeline(
        os.environ.get("CONNECT_URL", DEFAULT_CONNECT_URL),
        os.environ.get("KAFKA_BOOTSTRAP", DEFAULT_BOOTSTRAP),
    )
    with db.connect(Settings()) as conn:

        def clock() -> int:
            now = read_clock(conn)
            if now is None:
                raise RuntimeError("the simulated clock is not set: start the live stream")
            return now

        run(instance, pipeline, clock)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(f"usage: {sys.argv[0]} <pipeline_fault instance.json>")
    main(sys.argv[1])
