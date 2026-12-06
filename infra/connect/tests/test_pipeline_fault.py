"""Tests of the pipeline fault script: its timing (unit) and its effect on the stack.

The integration tests need the core stack (`make up PROFILE=core`, `make connectors-apply`).
"""

import importlib.util
import json
import time
import uuid
from pathlib import Path

import pytest
from confluent_kafka import Producer, TopicPartition
from confluent_kafka.admin import AdminClient, NewTopic
from kafka_helpers import end_positions, read

SCRIPT = Path(__file__).resolve().parents[1] / "pipeline_fault.py"
spec = importlib.util.spec_from_file_location("pipeline_fault", SCRIPT)
pipeline_fault = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pipeline_fault)

WINDOW = {"start": "2026-11-10", "end": "2026-11-11"}


def instance(mode, table="orders", kind="pipeline_fault", window=WINDOW):
    return {
        "id": f"{kind}-01",
        "type": kind,
        "window": window,
        "scope": {"table": table},
        "parameters": {"mode": mode},
    }


class FakePipeline:
    def __init__(self, clock):
        self.clock = clock
        self.calls = []
        self.offsets = iter([{0: 10, 1: 20}, {0: 15, 1: 20}])

    def pause(self):
        self.calls.append(("pause", self.clock.now))

    def resume(self):
        self.calls.append(("resume", self.clock.now))

    def end_offsets(self, topic):
        self.calls.append(("end_offsets", topic, self.clock.now))
        return next(self.offsets)

    def duplicate(self, topic, since, until):
        self.calls.append(("duplicate", topic, since, until))
        return 5


class FakeClock:
    """Simulated time that moves one hour each time the script waits."""

    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def sleep(self, _seconds):
        self.now += 3600


def run(fault, start):
    clock = FakeClock(start)
    pipeline = FakePipeline(clock)
    pipeline_fault.run(fault, pipeline, clock, clock.sleep, log=lambda _: None)
    return pipeline.calls


def test_a_pause_covers_exactly_the_window():
    start, end = pipeline_fault.window_bounds(WINDOW)
    calls = run(instance("pause"), start - 5 * 3600)
    assert [c[0] for c in calls] == ["pause", "resume"]
    assert start <= calls[0][1] < start + 3600
    assert end <= calls[1][1] < end + 3600


def test_duplicates_copy_what_the_window_wrote_to_the_table_topic():
    start, end = pipeline_fault.window_bounds(WINDOW)
    calls = run(instance("duplicates", table="order_lines"), start - 3600)
    assert [c[0] for c in calls] == ["end_offsets", "end_offsets", "duplicate"]
    assert calls[0][1] == "atlas.erp.order_lines"
    assert start <= calls[0][2] and end <= calls[1][2]
    assert calls[2][2:] == ({0: 10, 1: 20}, {0: 15, 1: 20})


def test_only_pipeline_faults_ahead_of_the_clock_are_run():
    start, end = pipeline_fault.window_bounds(WINDOW)
    with pytest.raises(ValueError, match="not a pipeline_fault"):
        run(instance("pause", kind="stockout"), start)
    with pytest.raises(ValueError, match="past its window"):
        run(instance("pause"), end)


def test_the_window_starts_at_local_midnight():
    start, end = pipeline_fault.window_bounds(WINDOW)
    assert end - start == 24 * 3600
    assert time.gmtime(start).tm_hour == 23  # 00:00 in Morocco (UTC+1) outside Ramadan


# --- On the running stack ---------------------------------------------------------------


@pytest.fixture
def pipeline(env, kafka_bootstrap):
    url = f"http://localhost:{env.get('KAFKA_CONNECT_PORT', '8083')}"
    cdc = pipeline_fault.CdcPipeline(url, kafka_bootstrap)
    yield cdc
    if cdc.state() == "PAUSED":
        cdc.resume()


def wait_for_state(pipeline, state, timeout_s=30):
    deadline = time.monotonic() + timeout_s
    while pipeline.state() != state:
        assert time.monotonic() < deadline, f"connector not {state}"
        time.sleep(1)


@pytest.mark.integration
def test_a_paused_connector_holds_changes_and_delivers_them_on_resume(
    pipeline, kafka_bootstrap, psql
):
    order_id = psql(
        "postgres-source",
        "SELECT id FROM erp.orders WHERE status = 'DELIVERED' ORDER BY placed_at LIMIT 1",
        database="atlas",
    )
    positions = end_positions(kafka_bootstrap, "atlas.erp.orders")

    def updates(records):
        return [r for r in records if r.value and (r.value["after"] or {}).get("id") == order_id]

    pipeline.pause()
    wait_for_state(pipeline, "PAUSED")
    time.sleep(5)  # let the task finish what it had already polled
    psql(
        "postgres-source",
        f"UPDATE erp.orders SET status = status WHERE id = '{order_id}'",
        database="atlas",
    )
    held = read(kafka_bootstrap, positions, lambda rs: bool(updates(rs)), timeout_s=15)
    assert not updates(held), "a change went through while the connector was paused"

    pipeline.resume()
    wait_for_state(pipeline, "RUNNING")
    delivered = read(kafka_bootstrap, positions, lambda rs: bool(updates(rs)), timeout_s=90)
    assert updates(delivered), "the change held during the pause never arrived"


@pytest.mark.integration
def test_duplicates_deliver_every_message_of_the_slice_twice_in_its_partition(
    pipeline, kafka_bootstrap
):
    topic = f"test.pipeline-fault.{uuid.uuid4().hex[:8]}"
    config = pipeline_fault.client_config(kafka_bootstrap)
    admin = AdminClient(config)
    admin.create_topics([NewTopic(topic, num_partitions=3, replication_factor=3)])[topic].result()
    try:
        producer = Producer(config)
        for n in range(30):
            producer.produce(topic, key=json.dumps({"id": n % 7}), value=json.dumps({"n": n}))
        assert producer.flush(30) == 0
        until = pipeline.end_offsets(topic)
        assert pipeline.duplicate(topic, dict.fromkeys(until, 0), until) == 30

        starts = [TopicPartition(topic, p, 0) for p in until]
        records = read(kafka_bootstrap, starts, lambda rs: len(rs) >= 60, timeout_s=30)
        assert len(records) == 60
        partitions = {}
        for r in records:
            partitions.setdefault((json.dumps(r.key), json.dumps(r.value)), []).append(r.partition)
        assert len(partitions) == 30
        assert all(len(p) == 2 and p[0] == p[1] for p in partitions.values())
    finally:
        admin.delete_topics([topic])[topic].result()
