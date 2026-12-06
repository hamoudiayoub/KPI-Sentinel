-- Heartbeat table written by Debezium itself (heartbeat.action.query).
--
-- When the captured tables are quiet, the connector receives no change, cannot confirm
-- any position to the replication slot, and the slot keeps the WAL from being recycled.
-- A periodic write to this table, captured like any other change, lets the connector
-- move the slot forward. It lives outside the erp schema and is owned by debezium, the
-- only object that role may write.

CREATE SCHEMA debezium AUTHORIZATION debezium;

CREATE TABLE debezium.heartbeat (
    id       smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    beat_at  timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE debezium.heartbeat OWNER TO debezium;
INSERT INTO debezium.heartbeat (id) VALUES (1);

ALTER PUBLICATION sentinel_pub ADD TABLE debezium.heartbeat;
