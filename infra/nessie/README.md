# infra/nessie

Versioned Iceberg catalog of the lakehouse (`lake` profile, image `ghcr.io/projectnessie/nessie`). For each table, Nessie keeps the location of its current metadata file; every change to a table is a commit on a branch, like Git. Spark and Trino both use the branch `main` through the Nessie API v2 (http://nessie:19120/api/v2 inside the stack, http://localhost:19120 from the host).

Configuration is in environment variables of the compose service, no file:

- Version store `JDBC2` in the `nessie` database of `postgres-platform` (role `nessie`, password `NESSIE_DB_PASSWORD`), created by `infra/postgres/platform/init`. The commit log survives restarts.
- Heap limited to 256 MB; health on the management port (`/q/health/ready` on 9000, inside the container).
- No authentication: the port is bound to `127.0.0.1` only.

Look at the commit log:

```bash
curl -s "http://localhost:19120/api/v2/trees/main/history?fetch=ALL" | python -m json.tool
```

The web UI is at http://localhost:19120.
