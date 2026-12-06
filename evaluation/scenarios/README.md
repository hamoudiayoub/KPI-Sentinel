# evaluation/scenarios

Anomalies whose cause is known, injected into the simulated ERP so that detection and root cause analysis can be scored objectively.

| Path | Content |
|---|---|
| `templates/<type>.yaml` | One template per type: what the anomaly is, the metric it moves, the dimension path to its cause, the window length and the ranges of its parameters. |
| `scenario.schema.json` | JSON Schema (draft 2020-12) of an instance; `$defs/ground_truth` describes a ground truth file. |
| `instances/` | Instances drawn by `sentinel-gen scenarios sample` (generated, not committed). |
| `../ground_truth/<run_id>/<scenario_id>.json` | What an investigation should find, written when a set of instances is applied (generated, not committed). |

## Types

| Type | Cause | Metric | Dimension path | Applied by |
|---|---|---|---|---|
| `stockout` | A brand, or its best-selling SKU, is out of stock in a warehouse; customers buy other products of the category | `units_sold` | warehouse → brand | generator |
| `rep_departure` | A sales rep leaves and nobody visits the portfolio, which orders less | `net_revenue` | warehouse → sales_rep | generator |
| `price_increase` | A category's list prices rise; demand follows a constant price elasticity; the increase is withdrawn at the end | `units_sold` | category | generator |
| `promo_end` | A promotion on a brand's products of a category ends; sales fall back from the promoted level | `units_sold` | category → brand | generator |
| `delivery_delay` | A warehouse delivers late and its customers cancel more | `on_time_delivery_rate` | warehouse | generator |
| `channel_competitor` | An online competitor opens in a city: its e-commerce orders drop | `net_revenue` | region → city → channel | generator |
| `returns_spike` | A quality problem: a brand's products of a category come back several times more | `return_rate` | category → brand | generator |
| `mix_shift` | In a region, orders move from one channel to another; the region's total holds | `order_count` | region → channel | generator |
| `pipeline_fault` | The CDC connector is paused, or a table's changes are delivered twice | `order_count` or `units_sold` | none (`data_quality`) | `make pipeline-fault` |
| `seasonal_control` | Negative control: a public holiday or the first days of Ramadan; no abnormal cause | `net_revenue` | none (`seasonal`) | nothing: the calendar already holds it |

Dimension values are the ERP's natural keys: region code, city name, channel, category name, brand name, sales rep code, warehouse code.

`magnitude` is the expected relative change of the metric in the scope over the window, against what it would have been without the cause: `-0.3` is a 30 % drop. For `promo_end` the counterfactual is the promotion going on. It is computed from the market at sampling time (`--market-seed`, 42 by default, the seed of `sentinel-gen seed`); seasonal controls have none.

## Sample, then apply

```bash
uv run --package event-generator sentinel-gen scenarios sample --n 50 --seed 7 \
    --out evaluation/scenarios/instances
uv run --package event-generator sentinel-gen backfill --force \
    --scenarios evaluation/scenarios/instances        # SENTINEL_GEN_DB_* set, live stream stopped
uv run --package event-generator sentinel-gen live --scenarios evaluation/scenarios/instances
make pipeline-fault SCENARIO=evaluation/scenarios/instances/pipeline_fault-01.json
```

- **Windows.** Business and seasonal windows fall in the backfilled history, after a warm-up (`--warmup-days 56`), so the backfill applies them. Pipeline faults fall in the first `--live-days 21` days after the history: they need the live stream and the running pipeline. `--months` and `--end` must match the backfill's.
- **No overlap.** Two instances may share days only if they touch different regions or different categories, and a few calm days (`calm_days` of the template) follow each one before another may touch the same scope. So every anomaly has one cause.
- **Determinism.** The same seed, templates and market give the same instances. The run id is a hash of the instance set, so the same instances always give the same ground truth, byte for byte.
- **Backfill and live.** The backfill applies the instances whose window falls in the history. The live stream applies the ones still ahead of its clock: it writes the price changes, the promotion and the stock-outs when simulated time reaches them, idempotently, so a restart replays nothing. Both commands write the ground truth of the whole set.
- **Pipeline faults.** `infra/connect/pipeline_fault.py` waits for the simulated clock. A pause stops the ERP connector for the window: changes arrive late, none is lost. Duplicates copy every message the table's topic received during the window a second time, in the same partition; a consumer that deduplicates on `source.lsn` is unaffected (see [docs/kafka.md](../../docs/kafka.md#delivery-guarantees)).

## Adding a type

1. A template `templates/<type>.yaml` and the type in `scenario.schema.json` (enum and scope rule).
2. The draw in `sentinel_gen/scenarios/sampler.py`: scope, expected magnitude, the regions and categories it touches.
3. If the generator applies it: its effect in `sentinel_gen/scenarios/effects.py`, through the knobs of `DayEffects`.
4. A test that measures the effect against the same history without it (`services/event-generator/tests/test_scenarios.py`).
