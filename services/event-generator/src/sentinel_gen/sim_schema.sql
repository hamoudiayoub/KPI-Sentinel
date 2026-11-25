-- State of the simulator, outside the captured erp schema (not in the publication).
-- Created idempotently by the generator; it never holds business data of its own.

CREATE SCHEMA IF NOT EXISTS sim;

-- Simulated clock: the live stream has produced every event before sim_time.
CREATE TABLE IF NOT EXISTS sim.clock (
    id          smallint PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    sim_time    timestamptz NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
-- Set by live ticks only: tells other commands that the live stream is running.
ALTER TABLE sim.clock ADD COLUMN IF NOT EXISTS live_heartbeat_at timestamptz;

-- Future lifecycle steps of the orders that are not final yet.
CREATE TABLE IF NOT EXISTS sim.order_schedule (
    order_id         uuid PRIMARY KEY,
    confirm_at       timestamptz,
    cancel_at        timestamptz,
    ship_at          timestamptz,
    deliver_at       timestamptz,
    promised_on      date NOT NULL,
    delivered_units  integer NOT NULL
);
CREATE INDEX IF NOT EXISTS order_schedule_confirm_at ON sim.order_schedule (confirm_at);
CREATE INDEX IF NOT EXISTS order_schedule_cancel_at ON sim.order_schedule (cancel_at);
CREATE INDEX IF NOT EXISTS order_schedule_ship_at ON sim.order_schedule (ship_at);
CREATE INDEX IF NOT EXISTS order_schedule_deliver_at ON sim.order_schedule (deliver_at);

-- Returns decided at delivery time, written to erp.returns when they happen.
CREATE TABLE IF NOT EXISTS sim.pending_returns (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id     uuid NOT NULL,
    product_id   bigint NOT NULL,
    quantity     integer NOT NULL,
    amount       numeric(12, 2) NOT NULL,
    reason       text NOT NULL,
    return_at    timestamptz NOT NULL
);
CREATE INDEX IF NOT EXISTS pending_returns_return_at ON sim.pending_returns (return_at);
