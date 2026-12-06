# services/event-generator

Python: generates reference data, 18 months of history, the real-time order stream and anomaly scenarios with ground truth in the simulated ERP.

The market is described in [`config/atlas.yaml`](config/atlas.yaml): the 12 regions of Morocco and their main cities, 5 warehouses, 40 sales reps, 2,000 points of sale split by channel, 8 categories, 15 fictional brands and 300 SKUs. Geography is real; every company, person and brand name is fictional.

## Commands

Inside the local stack (the database password comes from `infra/compose/.env`):

```bash
make up PROFILE=core            # the event-generator service seeds and backfills an empty ERP, then goes live
make logs S=event-generator
curl -s localhost:8094/metrics | grep sentinel_gen_
make gen ARGS="fingerprint"     # SHA-256 of each table's content
```

To replace the data, stop the live stream first (the commands refuse while it runs):

```bash
docker compose -f infra/compose/docker-compose.yml stop event-generator
make seed SEED=7 FORCE=1                  # other reference data
make gen ARGS="backfill --force"          # regenerate the 18 months of history
docker compose -f infra/compose/docker-compose.yml start event-generator
```

From the host, with the `SENTINEL_GEN_DB_*` variables set (`HOST`, `PORT`, `NAME`, `USER`, `PASSWORD`):

```bash
uv run --package event-generator sentinel-gen seed --seed 42 [--force]
```

| Command | What it does |
|---|---|
| `seed` | Loads geography, warehouses, sales reps, customers, brands, categories, products and opening stock, in one transaction. Refuses to touch a non-empty ERP unless `--force`, which empties every ERP table first. |
| `backfill` | Generates the order history before `--end` (default 2026-11-01): price changes, promotions, orders, lines, deliveries and returns, one transaction per month. `--months 18`, `--scale 1.0` (order volume), `--seed 42`. Refuses to touch existing transactions unless `--force`. The model is described in [MODEL.md](MODEL.md). |
| `backfill --scenarios <folder>` | Applies the scenario instances whose window falls in the history, and writes their ground truth to `evaluation/ground_truth/<run_id>/` (`--ground-truth` to change it). |
| `live` | Runs the live stream (see below). `--speed 60` simulated seconds per real second, `--rate-scale 1.0`, `--late-ratio 0` and `--max-lateness 2h` for late events, `--bootstrap` to seed and backfill an empty ERP first, `--scenarios <folder>` to apply the scenario instances still ahead of the clock. |
| `scenarios sample` | Draws anomaly scenarios with a known cause (`--n 50 --seed 7 --out <folder>`), with non-overlapping windows and scopes; see [evaluation/scenarios](../../evaluation/scenarios/README.md). Pure: no database. |
| `fingerprint` | Prints a SHA-256 per table, computed on the business content (audit timestamps and database-assigned keys excluded), to compare two runs. |

## Determinism

One seeded random generator is consumed in a fixed order, and every row carries an explicit id, so the same seed always gives the same data, down to the fingerprint. Rows are loaded with `COPY` through a temporary table, then inserted with `OVERRIDING SYSTEM VALUE` to keep the generated ids; identity sequences are moved past them.

## Live stream

The live stream continues the history from its end date, on a simulated clock persisted in the `sim` schema (outside the captured `erp` schema). Each tick covers a simulated interval and runs in one transaction:

1. lifecycle steps that fall due: confirmation (a delivery is scheduled), cancellation (a confirmed order's delivery fails), shipping (stock is taken from the warehouse), delivery, and returns;
2. restocking of products below their reorder point;
3. occasional price increases and new promotions, at the history's average pace;
4. new orders, at the rate of the demand model for that time of day;
5. the clock moves to the end of the interval.

A restart resumes at the persisted clock, so nothing is skipped or written twice, and stopping (`SIGTERM`) ends the current tick and exits within a few seconds. The backfill hands its open orders and future returns over to the live stream through the same `sim` tables.

With `--late-ratio`, a share of the new orders gets a business timestamp (`placed_at`) up to `--max-lateness` in the past, to exercise late data downstream.

Metrics on `:8094/metrics`: `sentinel_gen_events_total{type}` (orders, lines, status changes, stock movements, restocks, price changes, promotions, returns, and the changes and stock-outs written for scenarios), `sentinel_gen_expected_orders_total` (the demand model's target, to compare with created orders), `sentinel_gen_sim_clock_seconds`, `sentinel_gen_tick_duration_seconds`.

## Tests

```bash
uv run pytest services/event-generator -m "not integration"   # pure, no network or Docker
uv run pytest services/event-generator -m integration         # Testcontainers Postgres + ERP migrations
uv run pytest services/event-generator -k scenario             # scenario sampling and the effect of each type
```
