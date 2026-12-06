# infra/trino

Trino SQL engine (`lake` profile, image `trinodb/trino`): the engine of dbt, of the semantic layer and of the agent. Mounted into `/etc/trino` over the image defaults:

| File | Role |
|---|---|
| `etc/catalog/lakehouse.properties` | Catalog `lakehouse`: Iceberg connector, Nessie catalog (branch `main`), native S3 file system on MinIO with path-style URLs. S3 keys come from the environment (`${ENV:LAKEHOUSE_S3_ACCESS_KEY}`). |
| `etc/jvm.config` | The image's JVM options with a 1 GB heap, to fit the 1.5 GB container limit. |
| `etc/access-control.properties`, `etc/rules.json` | File-based access control (below). |
| `init/create-schemas.sql` | Run by the one-shot `trino-init` container at every start: one schema per layer, `IF NOT EXISTS`. |

Schemas: `bronze`, `silver`, `staging`, `intermediate`, `gold`, `quality` ([docs/02-architecture.md](../../docs/02-architecture.md#4-data) §4). Tables are Iceberg format version 2, under `s3://lakehouse/warehouse/`.

## Access control

`rules.json` is read at startup; the first matching rule wins.

- `agent_ro`, the user of the root cause analysis agent: catalog `lakehouse` read-only and no other catalog; `SELECT` on every table of `gold` and on `quality.dq_results` only; it owns no schema, sees and kills only its own queries.
- No user may impersonate another (`impersonation` is empty), so `SET SESSION AUTHORIZATION` cannot be used to leave these limits.
- Every other user (Spark is not a Trino user; dbt and administration use `sentinel`) has full access.

Trino has no authentication yet: the user name is the one the client declares, and the port is bound to `127.0.0.1`. The rules constrain what the agent can do once it connects as `agent_ro`.

## Use

```bash
docker compose -f infra/compose/docker-compose.yml exec trino trino --execute "SHOW SCHEMAS FROM lakehouse"
docker compose -f infra/compose/docker-compose.yml exec trino trino --user agent_ro
```

From the host: `localhost:8088` (`TRINO_PORT`), web UI at http://localhost:8088/ui.
