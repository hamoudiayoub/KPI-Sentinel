"""Checks change data capture from the ERP to Kafka, end to end, on the running stack.

Run after `make up PROFILE=core`, once the initial snapshot is complete.
"""

import json
import time
import urllib.request

import pytest
from kafka_helpers import end_positions, message_count, read

pytestmark = pytest.mark.integration

CONNECT = "http://localhost:8083"
ERP_TABLES = [
    "regions", "cities", "warehouses", "sales_reps", "customers", "brands", "categories",
    "products", "price_changes", "promotions", "orders", "order_lines", "deliveries",
    "returns", "inventory",
]  # fmt: skip


def connector_status():
    with urllib.request.urlopen(f"{CONNECT}/connectors/atlas-erp/status", timeout=10) as response:
        return json.load(response)


def wait_until_running(timeout_s=120):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            status = connector_status()
            tasks = [t["state"] for t in status["tasks"]]
            if status["connector"]["state"] == "RUNNING" and tasks == ["RUNNING"]:
                return
        except OSError:
            pass
        time.sleep(2)
    raise AssertionError("the connector did not come back to RUNNING")


def erp(psql, sql):
    return psql("postgres-source", sql, database="atlas")


def test_the_connector_and_its_task_are_running():
    status = connector_status()
    assert status["connector"]["state"] == "RUNNING"
    assert [t["state"] for t in status["tasks"]] == ["RUNNING"]


@pytest.mark.parametrize("table", ERP_TABLES)
def test_the_snapshot_created_one_topic_per_table(kafka_bootstrap, psql, table):
    rows_at_most = int(erp(psql, f"SELECT count(*) FROM erp.{table}"))
    messages = message_count(kafka_bootstrap, f"atlas.erp.{table}")
    if table in ("regions", "cities", "warehouses", "brands", "categories"):
        assert messages >= rows_at_most  # static tables: every row was snapshotted
    else:
        assert messages > 0


def test_an_order_update_carries_before_and_after_within_five_seconds(kafka_bootstrap, psql):
    positions = end_positions(kafka_bootstrap, "atlas.erp.orders")
    order_id = erp(
        psql,
        "UPDATE erp.orders SET status = status WHERE id = ("
        " SELECT id FROM erp.orders WHERE status = 'DELIVERED' ORDER BY placed_at LIMIT 1)"
        " RETURNING id",
    )

    def updated(records):
        return any(r.key == {"id": order_id} and r.value and r.value["op"] == "u" for r in records)

    records = read(kafka_bootstrap, positions, updated, timeout_s=30)
    event = next(
        r for r in records if r.key == {"id": order_id} and r.value and r.value["op"] == "u"
    )
    assert (
        event.value["before"]["status"] == "DELIVERED"
    )  # full previous row (REPLICA IDENTITY FULL)
    assert event.value["after"]["status"] == "DELIVERED"
    assert event.value["before"]["customer_id"] == event.value["after"]["customer_id"]
    latency_ms = event.timestamp_ms - event.value["source"]["ts_ms"]
    assert latency_ms < 5000, latency_ms


def test_a_delete_is_captured_and_followed_by_a_tombstone(kafka_bootstrap, psql):
    positions = end_positions(kafka_bootstrap, "atlas.erp.regions")
    region_id = int(
        erp(
            psql,
            "INSERT INTO erp.regions (code, name) VALUES ('ZZT', 'CDC test region') RETURNING id",
        )
    )
    erp(psql, f"DELETE FROM erp.regions WHERE id = {region_id}")
    key = {"id": region_id}

    def complete(records):
        return any(r.key == key and r.value is None for r in records)

    events = [r for r in read(kafka_bootstrap, positions, complete, timeout_s=30) if r.key == key]
    assert [e.value["op"] if e.value else "tombstone" for e in events] == ["c", "d", "tombstone"]
    assert events[1].value["before"]["id"] == region_id
    assert events[1].value["after"] is None


def touch_delivered_order(psql, rank):
    """A no-op update of the rank-th oldest delivered order: a change event, same business data.

    The test makes its own changes: the live stream follows business hours, so it may create
    no order at all while the test runs.
    """
    return erp(
        psql,
        "UPDATE erp.orders SET status = status WHERE id = ("
        " SELECT id FROM erp.orders WHERE status = 'DELIVERED' ORDER BY placed_at"
        f" OFFSET {rank} LIMIT 1) RETURNING id",
    )


def updated_orders(records):
    return {r.key["id"] for r in records if r.value and r.value["op"] == "u"}


def test_capture_resumes_after_a_connect_restart_without_missing_changes(
    kafka_bootstrap, psql, compose
):
    positions = end_positions(kafka_bootstrap, "atlas.erp.orders")
    touched = {touch_delivered_order(psql, 1)}
    result = compose("stop", "kafka-connect", timeout_s=120)
    assert result.returncode == 0, result.stderr
    touched.add(touch_delivered_order(psql, 2))  # committed while nothing captures
    result = compose("start", "kafka-connect", timeout_s=120)
    assert result.returncode == 0, result.stderr
    wait_until_running(timeout_s=180)
    touched.add(touch_delivered_order(psql, 3))

    records = read(
        kafka_bootstrap, positions, lambda rs: touched <= updated_orders(rs), timeout_s=120
    )
    missing = touched - updated_orders(records)
    assert not missing, f"changes lost across the restart: {sorted(missing)}"
    events = [(r.key["id"], r.value["op"], r.value["source"]["lsn"]) for r in records if r.value]
    duplicates = len(events) - len(set(events))
    print(f"\nrestart: {len(events)} order events read, {duplicates} duplicates")
