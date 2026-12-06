# infra/minio

S3-compatible object storage of the lakehouse (`lake` profile). MinIO no longer publishes images, so the stack runs its community-maintained fork, `pgsty/silo`, a drop-in replacement ([ADR-0013](../../docs/adr/0013-minio-community-fork-image.md)). The compose service is still called `minio`.

| File | Role |
|---|---|
| `init.sh` | Run by the one-shot `minio-init` container (`pgsty/mc`) at every start: creates the buckets and the service account, idempotently. |
| `lakehouse-policy.json` | Policy `lakehouse-readwrite`: list, read, write and delete objects in the two buckets, nothing else. |

| Bucket | Content |
|---|---|
| `lakehouse` | Iceberg tables: data and metadata files under `warehouse/<schema>/<table>-<id>/`. |
| `checkpoints` | Spark Structured Streaming checkpoints. |

## Credentials

Two accounts, both set in `infra/compose/.env` (dummy local values in `.env.example`):

- `MINIO_ROOT_USER` / `MINIO_ROOT_PASSWORD`: the administrator, used only by `minio-init` and the console.
- `LAKEHOUSE_S3_ACCESS_KEY` / `LAKEHOUSE_S3_SECRET_KEY`: the service account of Spark and Trino, limited by the policy above.

## Use

- S3 API: http://localhost:9000 (`MINIO_API_PORT`), path-style URLs, region `us-east-1`.
- Console: http://localhost:9001 (`MINIO_CONSOLE_PORT`), with the administrator account.
- `mc` from the host: `docker compose -f infra/compose/docker-compose.yml run --rm --entrypoint sh minio-init`, then `mc alias set local http://minio:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD"`.
