# pipelines/streaming

PySpark Structured Streaming (ADR-0004): Kafka to bronze Iceberg tables, idempotent MERGE into silver, event-time handling, table maintenance.

## Spark image

`Dockerfile` builds the image of every Spark job, `kpi-sentinel/spark:local`:

| Component | Version | Role |
|---|---|---|
| `apache/spark` base image | 4.1.4, Scala 2.13, Java 21, Python 3.10 | Spark, PySpark |
| `iceberg-spark-runtime-4.1_2.13` | 1.12.0 | Iceberg tables, `NessieCatalog` |
| `iceberg-aws-bundle` | 1.12.0 | `S3FileIO`: Iceberg files on MinIO |
| `nessie-spark-extensions-4.1_2.13` | 0.110.1 | Nessie SQL (`SHOW REFERENCE`, branches) |

Jars are downloaded from Maven Central at build time and checked against pinned SHA-256 sums. `conf/spark-defaults.conf` declares the catalog `lakehouse`, the same one Trino exposes, and runs Spark in local mode with a 1 GB driver. The compatibility of these versions is recorded in [docs/02-architecture.md](../../docs/02-architecture.md) §12: change them together.

The image's Python is 3.10 (Ubuntu 22.04), not the 3.12 of the workspace: code that runs inside Spark must stay 3.10-compatible.

## Run a job

The `spark` compose service (profile `tools`) runs one-off jobs against the `lake` profile, with the lakehouse S3 account and this folder mounted at `/opt/sentinel/streaming`:

```bash
docker compose -f infra/compose/docker-compose.yml run --rm spark \
    spark-submit /opt/sentinel/streaming/<job>.py
docker compose -f infra/compose/docker-compose.yml run --rm spark spark-sql   # interactive SQL
```

## Smoke test

```bash
make up PROFILE=lake
uv run python pipelines/streaming/tests/smoke_spark_trino.py
```

It checks that Spark and Trino read each other's tables, that the data files are in MinIO, that Nessie logs both engines' commits, and that Trino's `agent_ro` user stays inside `gold` and `quality.dq_results` (`tests/test_lakehouse.py`; the Spark side is `tests/spark_roundtrip.py`).
