# Kafka cluster

Three Kafka nodes (`kafka-1`, `kafka-2`, `kafka-3`, image `apache/kafka:4.4.0`) run in KRaft mode in the `core` profile. They carry the change data capture of the ERP and the platform's domain events (ADR-0002).

## KRaft and Raft

Kafka no longer needs ZooKeeper: cluster metadata (topics, partitions, leaders, in-sync replicas) is itself stored in an internal log, `__cluster_metadata`, replicated with the Raft consensus protocol among the **controllers**.

Here each node is both broker and controller (`process.roles=broker,controller`), and the three controllers form the voter set `1@kafka-1:9093, 2@kafka-2:9093, 3@kafka-3:9093`. One controller is the active leader; a metadata change is committed once a **majority** of voters (2 of 3) has written it. Hence:

- one controller down: the remaining two still form a majority, metadata keeps changing (leader elections, in-sync replica updates);
- two controllers down: no majority, the metadata is frozen until a second node returns.

Combined mode keeps the local stack small. In production, controllers usually run on dedicated nodes so that losing brokers never costs the quorum.

```bash
docker compose -f infra/compose/docker-compose.yml exec kafka-1 \
  /opt/kafka/bin/kafka-metadata-quorum.sh --bootstrap-server kafka-1:29092 describe --status
```

## Replication, ISR and acks

Every partition has three replicas (`default.replication.factor=3`): one **leader**, which serves reads and writes, and two **followers**, which copy it. The **in-sync replica set (ISR)** lists the replicas that are caught up; a follower that has not fetched for `replica.lag.time.max.ms` (30 s by default) is removed from it.

A producer chooses how many acknowledgements it waits for:

| `acks` | The write is acknowledged when… | Risk |
|---|---|---|
| `0` | it is sent | Lost on any failure |
| `1` | the leader has written it | Lost if the leader dies before a follower copied it |
| `all` | every replica of the ISR has written it | None, as long as the ISR is large enough |

With `acks=all`, `min.insync.replicas=2` sets "large enough": if the ISR shrinks below two replicas, the leader refuses the write with `NotEnoughReplicas` instead of accepting a write held by a single copy. The platform's producers use `acks=all` with idempotence enabled.

Two more settings protect the data:

- `unclean.leader.election.enable=false`: a replica that is out of the ISR never becomes leader, so no acknowledged write is silently dropped.
- `auto.create.topics.enable=false`: a typo in a topic name fails instead of creating a new, unreplicated topic.

## What happens when nodes go down

Measured on the local stack (`infra/kafka/tests/test_cluster.py`):

| Nodes down | Controllers | Writes with `acks=all` | Reads |
|---|---|---|---|
| 0 | Quorum (3/3) | Accepted | Served |
| 1 | Quorum (2/3) | Accepted. Partitions led by the lost node elect a new leader; their ISR shrinks to two replicas after up to 30 s, during which writes wait | Served; every acknowledged message is read back |
| 2 | No quorum (1/3) | Refused: the producer gets no acknowledgement and the write expires (`REQUEST_TIMED_OUT`, then `Expiring … record(s)`) | Only partitions led by the surviving node |
| 3 | — | Refused | None |

With two nodes down, the failure is a timeout rather than `NotEnoughReplicas`: the leader would have to shrink the ISR to reject the write, but shrinking the ISR is a metadata change, and without a controller quorum no metadata change can commit. Either way, **no write is acknowledged, so no acknowledged data is lost**. When the nodes return, the followers catch up from the leader and rejoin the ISR.

## Topics as code

Application topics are declared in [`infra/kafka/topics.yaml`](../infra/kafka/topics.yaml) and applied by the one-shot `kafka-init` service on every `make up`. Applying is idempotent: missing topics are created, partitions can grow but never shrink, and the declared configs are set on every run. CDC topics (`atlas.erp.*`) are created by Kafka Connect.

| Topic | Partitions | Retention |
|---|---|---|
| `sentinel.anomaly.detected.v1` | 6 | 14 days |
| `sentinel.investigation.requested.v1` | 6 | 14 days |
| `sentinel.investigation.step.v1` | 6 | 7 days |
| `sentinel.investigation.completed.v1` | 6 | 30 days |

## Change data capture with Debezium

Kafka Connect (`kafka-connect`, image `quay.io/debezium/connect:3.7.1.Final`) runs in distributed mode: connector configurations, offsets and statuses live in the replicated topics `_connect_configs`, `_connect_offsets` and `_connect_status`, so the container holds no state. The `connect-init` job applies every file of `infra/connect/connectors/` with `PUT /connectors/<name>/config`, which creates or updates a connector and is safe to repeat (`make connectors-apply`, `make connector-status`).

The `atlas-erp` connector (`infra/connect/connectors/atlas-erp.json`) reads the WAL of the ERP through logical decoding:

- **Publication and slot**: `pgoutput`, the publication `sentinel_pub` created by the migrations (the connector may not create or alter it), and the replication slot `sentinel_slot`. The slot remembers the last position the connector confirmed, so PostgreSQL keeps the WAL until it is read.
- **Initial snapshot**: on first start, the connector reads every table in a consistent snapshot (`op: r`), then streams changes from the snapshot's position, so no change falls between the two.
- **Topics**: one per table, `atlas.erp.<table>`, created by Connect (`topic.creation.*`) with replication factor 3.
- **Messages**: JSON without embedded schema. The key is the primary key (`{"id": …}`); the value is the Debezium envelope `{before, after, source, op, ts_ms}`, with `op` `r` (snapshot), `c`, `u` or `d`, and `source` holding the transaction, the LSN and the commit time (`ts_ms`). Decimals are strings (`"129.50"`), so amounts stay exact; timestamps with time zone are ISO 8601 strings; dates are days since 1970-01-01.
- **Deletes**: a `d` event (`before` set, `after` null) followed by a tombstone (same key, null value), which lets log compaction drop the key.
- **Previous image**: `orders` and `inventory` use `REPLICA IDENTITY FULL`, so their updates carry the whole previous row (status transitions, stock before and after); other tables only carry their key in `before`.
- **Heartbeat**: every 10 s the connector writes to `debezium.heartbeat`, a table it owns and that the publication includes. Without it, quiet periods would leave the slot unconfirmed and WAL would pile up on the source.
- **Secrets**: the connector reads `${env:DEBEZIUM_DB_PASSWORD}` through Kafka's environment variable config provider; the password never appears in the connector configuration or in the Connect REST API.

### Delivery guarantees

Debezium delivers at least once. Connect commits source offsets periodically, after the records are acknowledged by Kafka (`acks=all`). After a crash, the connector restarts from the last committed offset and replays the changes since then: they appear twice in the topic, with the same LSN. A graceful stop commits the offsets first, so a planned restart normally produces no duplicate. Consumers therefore deduplicate on the LSN or apply changes idempotently (the silver `MERGE` keeps the latest LSN per key).

## Access

| From | Bootstrap servers |
|---|---|
| Containers on the `sentinel` network | `kafka-1:29092,kafka-2:29092,kafka-3:29092` |
| The host | `localhost:9092,localhost:9094,localhost:9096` (ports from `infra/compose/.env`) |
| Kafka UI | http://localhost:8080 |
