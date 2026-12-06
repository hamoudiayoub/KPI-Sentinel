# infra/connect

Debezium connector configurations: `connectors/atlas-erp.json` (ERP CDC) and `connectors/platform-outbox.json` (platform transactional outbox).

- `connectors/<name>.json`: the configuration of one connector, applied as is with `PUT /connectors/<name>/config`. Secrets are references such as `${env:DEBEZIUM_DB_PASSWORD}`, resolved by the Connect worker.
- `apply-connectors.sh`: applies every connector, idempotently; run by the `connect-init` job on `make up`, or with `make connectors-apply`.
- `tests/`: end-to-end checks of the capture on the running stack (`make test-integration`).

```bash
make connectors-apply     # create or update the connectors
make connector-status     # state of each connector and task
```

How the capture works and what it guarantees: [docs/kafka.md](../../docs/kafka.md#change-data-capture-with-debezium).
