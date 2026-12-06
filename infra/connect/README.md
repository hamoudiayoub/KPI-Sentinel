# infra/connect

Debezium connector configurations: `connectors/atlas-erp.json` (ERP CDC) and `connectors/platform-outbox.json` (platform transactional outbox).

- `connectors/<name>.json`: the configuration of one connector, applied as is with `PUT /connectors/<name>/config`. Secrets are references such as `${env:DEBEZIUM_DB_PASSWORD}`, resolved by the Connect worker. `atlas-erp.json` also sets the CDC topics' partitions and retention (`topic.creation.*`) and routes order lines, deliveries and returns to their order's partition.
- `apply-connectors.sh`: applies every connector, idempotently; run by the `connect-init` job on `make up`, or with `make connectors-apply`.
- `pipeline_fault.py`: injects a `pipeline_fault` scenario on the live stream: pauses the ERP connector for the window, or delivers a table's changes twice ([evaluation/scenarios](../../evaluation/scenarios/README.md)).
- `tests/`: end-to-end checks of the capture on the running stack (`make test-integration`).

```bash
make connectors-apply     # create or update the connectors
make connector-status     # state of each connector and task
make pipeline-fault SCENARIO=evaluation/scenarios/instances/pipeline_fault-01.json
```

How the capture works and what it guarantees: [docs/kafka.md](../../docs/kafka.md#change-data-capture-with-debezium).
