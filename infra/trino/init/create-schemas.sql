-- Schemas of the lakehouse catalog, one per layer (docs/02-architecture.md §4).
-- Run by the trino-init container at every start; IF NOT EXISTS makes it idempotent.
CREATE SCHEMA IF NOT EXISTS lakehouse.bronze;
CREATE SCHEMA IF NOT EXISTS lakehouse.silver;
CREATE SCHEMA IF NOT EXISTS lakehouse.staging;
CREATE SCHEMA IF NOT EXISTS lakehouse.intermediate;
CREATE SCHEMA IF NOT EXISTS lakehouse.gold;
CREATE SCHEMA IF NOT EXISTS lakehouse.quality;
