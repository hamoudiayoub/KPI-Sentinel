"""Checks the CDC topics' partitioning and configuration on the running stack.

Run after `make up PROFILE=core` and `make connectors-apply`.
"""

import pytest
from kafka_helpers import describe_topic, end_positions, read

pytestmark = pytest.mark.integration

FACTS = ["orders", "order_lines", "deliveries", "returns", "inventory"]
REFERENCE = [
    "regions", "cities", "warehouses", "sales_reps", "customers", "brands", "categories",
    "products", "price_changes", "promotions",
]  # fmt: skip
SEVEN_DAYS_MS = 7 * 24 * 3600 * 1000


def erp(psql, sql):
    return psql("postgres-source", sql, database="atlas")


@pytest.mark.parametrize("table", FACTS)
def test_fact_topics_have_twelve_partitions_and_seven_days_of_retention(kafka_bootstrap, table):
    partitions, config = describe_topic(kafka_bootstrap, f"atlas.erp.{table}")
    assert partitions == 12
    assert config["cleanup.policy"] == "delete"
    assert int(config["retention.ms"]) == SEVEN_DAYS_MS


@pytest.mark.parametrize("table", REFERENCE)
def test_reference_topics_are_compacted(kafka_bootstrap, table):
    partitions, config = describe_topic(kafka_bootstrap, f"atlas.erp.{table}")
    assert partitions == 3
    assert config["cleanup.policy"] == "compact"


def test_an_order_and_all_its_children_land_in_the_same_partition(kafka_bootstrap, psql):
    order_id = erp(
        psql,
        "SELECT o.id FROM erp.orders o"
        " WHERE o.status = 'DELIVERED'"
        " AND EXISTS (SELECT 1 FROM erp.deliveries d WHERE d.order_id = o.id)"
        " AND EXISTS (SELECT 1 FROM erp.returns r WHERE r.order_id = o.id)"
        " ORDER BY o.placed_at LIMIT 1",
    )
    assert order_id, "no delivered order with a return in the ERP"
    tables = ["orders", "order_lines", "deliveries", "returns"]
    positions = {t: end_positions(kafka_bootstrap, f"atlas.erp.{t}") for t in tables}
    rows = {
        t: int(erp(psql, f"SELECT count(*) FROM erp.{t} WHERE order_id = '{order_id}'"))
        for t in tables[1:]
    } | {"orders": 1}
    # No-op updates: every row of the order emits a change event, business data stays the same.
    erp(
        psql,
        [
            "BEGIN",
            f"UPDATE erp.orders SET status = status WHERE id = '{order_id}'",
            *(f"UPDATE erp.{t} SET order_id = order_id WHERE order_id = '{order_id}'"
              for t in tables[1:]),
            "COMMIT",
        ],
    )  # fmt: skip

    def of_the_order(table, records):
        field = "id" if table == "orders" else "order_id"
        return [
            r
            for r in records
            if r.value and r.value["op"] == "u" and r.value["after"][field] == order_id
        ]

    partitions = set()
    for table in tables:
        records = read(
            kafka_bootstrap,
            positions[table],
            lambda rs, t=table: len(of_the_order(t, rs)) >= rows[t],
            timeout_s=60,
        )
        events = of_the_order(table, records)
        assert len(events) == rows[table], f"{table}: {len(events)} of {rows[table]} events"
        partitions |= {e.partition for e in events}
    assert len(partitions) == 1, f"the order's events are spread over partitions {partitions}"
