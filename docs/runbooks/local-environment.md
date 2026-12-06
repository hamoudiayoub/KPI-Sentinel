# Runbook — Local environment

- **Service**: Docker Compose stack (`infra/compose/`)
- **Severity**: minor (development only)

## Start

```bash
cp infra/compose/.env.example infra/compose/.env   # once per clone
make up PROFILE=core                               # or PROFILE="core lake", or PROFILE=all
make ps
```

`make up` builds local images if needed, then returns once every long-running service is `healthy` and every one-shot service (migrations, topic creation) has exited successfully, or fails after 240 s. Profiles:

| Profile | Services |
|---|---|
| `core` | `postgres-source` (ERP, `atlas` database, schema applied by `flyway-source`), `postgres-platform` (`platform`, `keycloak`, `nessie`, `dagster` databases), `kafka-1` to `kafka-3`, `kafka-init` (topics), `kafka-ui` (http://localhost:8080), `event-generator` (seeds and backfills an empty ERP on first start, a few minutes, then runs the live stream; metrics on http://localhost:8094/metrics), `kafka-connect` (http://localhost:8083) and `connect-init` (applies the Debezium connector; its first snapshot reads the ERP, about 3.4 million rows, in a few minutes) |
| `lake` | `postgres-platform` (also in `core`: Nessie's commit log), `minio` (S3 API http://localhost:9000, console http://localhost:9001), `minio-init` (buckets `lakehouse` and `checkpoints`, service account `LAKEHOUSE_S3_ACCESS_KEY`), `nessie` (http://localhost:19120), `trino` (http://localhost:8088) and `trino-init` (one schema per layer). Runs without `core`: `make up PROFILE=lake` |
| `platform`, `obs` | Added with their components |
| `tools` | `spark`: one-off Spark jobs, `docker compose run --rm spark spark-submit <job.py>`; never started by `make up` |
| `all` | Every service |

Connect to a database:

```bash
make psql-source                      # interactive psql on the ERP database
make psql-source <<< "SELECT 1;"      # one statement
make psql-platform
```

From the host, use `127.0.0.1` and the ports from `infra/compose/.env`.

## Stop

```bash
make down          # stops every service; data volumes are kept
make logs          # follow all logs
make logs S=postgres-source
```

## Reset

```bash
make reset
```

`make reset` asks for confirmation, then stops the stack and deletes its data volumes. Only the answer `yes` deletes anything. Use it when the data is corrupt, or to re-run the database init scripts: they only run when a volume is created, so changing a password in `.env` has no effect on an existing volume.

## Verify

```bash
make test-integration   # wal_level, platform databases, role isolation
uv run python pipelines/streaming/tests/smoke_spark_trino.py   # lake: Spark and Trino share tables
```

## Common problems

### A port is already in use

Symptom: `ports are not available` or `bind: address already in use` during `make up`.

1. Find the owner: `netstat -ano | findstr :5432` on Windows, `lsof -i :5432` on Linux and macOS.
2. Either stop that process (for example a Postgres installed on the host), or change the port in `infra/compose/.env`, such as `POSTGRES_SOURCE_PORT=15432`.
3. `make down && make up PROFILE=core`.

### Docker runs out of memory

Symptoms: containers restart in a loop, `make up` times out, `docker stats` shows services at their limit, or exit code 137 in `make logs`.

1. Check the memory available to Docker: `docker info --format '{{.MemTotal}}'`.
2. Allocate at least 10 GB in Docker Desktop (Settings → Resources), or in `.wslconfig` (`memory=10GB`) on Windows with WSL2, then restart Docker.
3. With less memory, run profiles two at a time: `core` + `lake`, then `core` + `platform`.

### A service stays unhealthy

1. `make ps` to see which one, then `make logs S=<service>`.
2. For a database that will not start after a version change, the volume was created by an incompatible version: `make reset`.

## Escalation and follow-up

Open an issue with the output of `make ps`, `docker info` and the relevant logs.
