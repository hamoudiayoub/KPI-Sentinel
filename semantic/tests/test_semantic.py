"""Tests of the metric definitions and of their validator."""

import copy
import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "validate_semantic.py"
spec = importlib.util.spec_from_file_location("validate_semantic", SCRIPT)
validate_semantic = importlib.util.module_from_spec(spec)
sys.modules["validate_semantic"] = validate_semantic
spec.loader.exec_module(validate_semantic)

EXPECTED_METRICS = {
    "net_revenue", "gross_revenue", "discount_amount", "return_amount", "order_count",
    "avg_order_value", "units_sold", "units_per_order", "avg_unit_price", "active_customers",
    "orders_per_customer", "fill_rate", "on_time_delivery_rate", "return_rate",
}  # fmt: skip


@pytest.fixture(scope="module")
def semantic():
    return validate_semantic.load()


def with_metric(semantic, name, **changes):
    """A copy of the semantic layer where one metric's fields are replaced."""
    metrics = copy.deepcopy(semantic.metrics)
    metrics[name].update(changes)
    return validate_semantic.Semantic(
        metrics=metrics,
        files=semantic.files,
        dimensions=semantic.dimensions,
        hierarchies=semantic.hierarchies,
        schema=semantic.schema,
    )


def test_the_repository_definitions_are_valid(semantic):
    assert validate_semantic.validate(semantic) == []


def test_the_fourteen_metrics_are_defined(semantic):
    assert set(semantic.metrics) == EXPECTED_METRICS


def children(semantic, name):
    return [
        (c["metric"], c["sign"]) if isinstance(c, dict) else (c, 1)
        for c in semantic.metrics[name].get("decomposition", {}).get("children", [])
    ]


def test_the_net_revenue_tree_matches_the_architecture(semantic):
    assert semantic.metrics["net_revenue"]["decomposition"]["method"] == "additive"
    assert children(semantic, "net_revenue") == [
        ("gross_revenue", 1), ("discount_amount", -1), ("return_amount", -1),
    ]  # fmt: skip
    for parent, expected in {
        "gross_revenue": ["order_count", "avg_order_value"],
        "order_count": ["active_customers", "orders_per_customer"],
        "avg_order_value": ["units_per_order", "avg_unit_price"],
    }.items():
        assert semantic.metrics[parent]["decomposition"]["method"] == "multiplicative"
        assert [name for name, _ in children(semantic, parent)] == expected


def test_ratios_divide_two_aggregates(semantic):
    for definition in semantic.metrics.values():
        if definition["type"] == "ratio":
            assert definition["ratio"]["numerator"].endswith(")")
            assert definition["ratio"]["denominator"].endswith(")")


def test_an_unknown_child_is_reported(semantic):
    broken = with_metric(
        semantic, "gross_revenue",
        decomposition={"method": "multiplicative", "children": ["order_count", "basket_size"]},
    )  # fmt: skip
    assert "gross_revenue.yaml: unknown metric 'basket_size'" in validate_semantic.validate(broken)


def test_a_cycle_is_reported(semantic):
    broken = with_metric(
        semantic, "units_per_order",
        decomposition={"method": "multiplicative", "children": ["avg_order_value", "units_sold"]},
    )  # fmt: skip
    errors = validate_semantic.validate(broken)
    assert any(e.startswith("cycle in the metric tree") and "units_per_order" in e for e in errors)


def test_an_undeclared_dimension_is_reported(semantic):
    broken = with_metric(semantic, "units_sold", dimensions=["region", "season"])
    errors = validate_semantic.validate(broken)
    assert "units_sold.yaml: dimension 'season' is not declared in dimensions.yaml" in errors


def test_a_dimension_missing_from_the_table_is_reported(semantic):
    broken = with_metric(semantic, "fill_rate", dimensions=["region", "brand"])
    errors = validate_semantic.validate(broken)
    assert "fill_rate.yaml: dimension 'brand' is not available in gold.agg_service_daily" in errors


def test_a_schema_violation_is_reported(semantic):
    broken = with_metric(semantic, "return_rate", unit="percent")
    errors = validate_semantic.validate(broken)
    assert any(e.startswith("return_rate.yaml: unit:") for e in errors)


def test_a_ratio_without_its_ratio_block_is_reported(semantic):
    definition = copy.deepcopy(semantic.metrics["fill_rate"])
    del definition["ratio"]
    broken = with_metric(semantic, "fill_rate")
    broken.metrics["fill_rate"] = definition
    assert any(e.startswith("fill_rate.yaml") for e in validate_semantic.validate(broken))


def test_the_command_line_fails_on_an_invalid_layer(tmp_path, semantic, capsys):
    root = tmp_path / "semantic"
    (root / "metrics").mkdir(parents=True)
    (root / "schema").mkdir()
    source = validate_semantic.DEFAULT_ROOT
    (root / "dimensions.yaml").write_bytes((source / "dimensions.yaml").read_bytes())
    (root / "schema" / "metric.schema.json").write_bytes(
        (source / "schema" / "metric.schema.json").read_bytes()
    )
    (root / "metrics" / "lonely.yaml").write_text("name: other\n", encoding="utf-8")
    sys.argv = ["validate_semantic.py", str(root)]
    assert validate_semantic.main() == 1
    assert "differs from the file name" in capsys.readouterr().err
