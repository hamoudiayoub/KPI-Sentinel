# semantic

In-house semantic layer (ADR-0009): the single definition of metrics, used by `platform-api`, the detector and the agent. YAML declarations, validated by a JSON Schema, compiled to Trino SQL by `libs/semantic-core`.

## Layout

| Path | Content |
|---|---|
| `metrics/<name>.yaml` | One metric per file; the file name is the metric name. |
| `dimensions.yaml` | Dimensions metrics can be grouped by, the aggregate tables carrying each one, and the drill-down hierarchies (region → city, category → brand). |
| `schema/metric.schema.json` | JSON Schema of a metric file. |
| `calendar/` | Moroccan business calendar used by the generator and the detector. |
| `tests/` | Tests of the definitions and of the validator. |

## Metric types

- `base`: one aggregate over one table, such as `sum(net_revenue)` on `gold.agg_sales_daily`.
- `ratio`: `numerator / denominator`, both aggregated over the selected rows first. A ratio is never an average of row-level ratios.
- `derived`: an arithmetic expression over other metrics.

## Metric tree

`decomposition` tells the root-cause analysis how a change of a metric splits into the changes of its children:

```
net_revenue        = gross_revenue − discount_amount − return_amount   (additive)
gross_revenue      = order_count × avg_order_value                      (multiplicative)
order_count        = active_customers × orders_per_customer             (multiplicative)
avg_order_value    = units_per_order × avg_unit_price                   (multiplicative)
```

## Validation

```bash
make lint-semantic
uv run check-jsonschema --schemafile semantic/schema/metric.schema.json semantic/metrics/*.yaml
```

`scripts/validate_semantic.py` checks the schema of every file, then what one file cannot check alone: the name matches the file, every child and every operand of a derived expression exists, the tree has no cycle, and every dimension is declared and available in the metric's table. CI runs it in the Python job.

## Adding a metric

1. Create `metrics/<name>.yaml`; start from a metric of the same type.
2. Use only dimensions whose `available_in` lists the metric's table.
3. Run `make lint-semantic` and `uv run pytest semantic`.
