"""Static checks of the ERP connector configuration: topic groups and partition routing."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
CONFIG = json.loads(
    (ROOT / "infra" / "connect" / "connectors" / "atlas-erp.json").read_text(encoding="utf-8")
)
MIGRATIONS = ROOT / "infra" / "postgres" / "source" / "migrations"
FACTS = {"orders", "order_lines", "deliveries", "returns", "inventory"}


def erp_tables():
    """Every table the migrations create in the erp schema, so a new table cannot be forgotten."""
    sql = "\n".join(p.read_text(encoding="utf-8") for p in sorted(MIGRATIONS.glob("V*.sql")))
    return set(re.findall(r"CREATE TABLE erp\.([a-z_]+)", sql, flags=re.IGNORECASE))


def matches(pattern_key, table):
    return re.fullmatch(CONFIG[pattern_key], f"atlas.erp.{table}") is not None


def test_the_migrations_define_the_expected_tables():
    tables = erp_tables()
    assert len(tables) == 15
    assert FACTS.issubset(tables)


@pytest.mark.parametrize("table", sorted(erp_tables()))
def test_every_erp_table_belongs_to_exactly_one_topic_group(table):
    groups = [g for g in ("facts", "reference") if matches(f"topic.creation.{g}.include", table)]
    assert groups == (["facts"] if table in FACTS else ["reference"])


def test_facts_have_twelve_partitions_and_seven_days_of_retention():
    assert CONFIG["topic.creation.groups"] == "facts,reference"
    assert CONFIG["topic.creation.facts.partitions"] == "12"
    assert CONFIG["topic.creation.facts.cleanup.policy"] == "delete"
    assert int(CONFIG["topic.creation.facts.retention.ms"]) == 7 * 24 * 3600 * 1000


def test_reference_topics_are_compacted():
    assert CONFIG["topic.creation.reference.cleanup.policy"] == "compact"


def test_orders_and_their_children_are_routed_by_the_order_id():
    routes = {
        name: CONFIG[f"predicates.{CONFIG[f'transforms.{name}.predicate']}.pattern"]
        for name in CONFIG["transforms"].split(",")
    }
    routed = {
        table: name
        for table in erp_tables()
        for name, pattern in routes.items()
        if re.fullmatch(pattern, f"atlas.erp.{table}")
    }
    assert routed == {
        "orders": "routeOrders",
        "order_lines": "routeOrderChildren",
        "deliveries": "routeOrderChildren",
        "returns": "routeOrderChildren",
    }
    assert CONFIG["transforms.routeOrders.partition.payload.fields"] == "change.id"
    assert CONFIG["transforms.routeOrderChildren.partition.payload.fields"] == "change.order_id"


def test_both_routes_hash_like_the_fact_topics_are_partitioned():
    # An order and its lines land together only if both routes use the same hash and the
    # same partition count, and that count is the real one of the fact topics.
    for name in ("routeOrders", "routeOrderChildren"):
        assert CONFIG[f"transforms.{name}.type"].endswith("PartitionRouting")
        assert CONFIG[f"transforms.{name}.partition.hash.function"] == "murmur"
        topic_num = CONFIG[f"transforms.{name}.partition.topic.num"]
        assert topic_num == CONFIG["topic.creation.facts.partitions"]
