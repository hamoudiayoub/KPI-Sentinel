"""State of the simulator in the `sim` schema: clock, open-order schedules, pending returns."""

from __future__ import annotations

from importlib import resources

import psycopg


def ensure_sim_schema(conn: psycopg.Connection) -> None:
    script = resources.files("sentinel_gen").joinpath("sim_schema.sql").read_text("utf-8")
    conn.execute(script)


def read_clock(conn: psycopg.Connection) -> int | None:
    """Simulated time in seconds since the epoch, or None before the first run."""
    row = conn.execute("SELECT extract(epoch FROM sim_time)::bigint FROM sim.clock").fetchone()
    return None if row is None else int(row[0])


class LiveStreamRunningError(RuntimeError):
    """The live stream is writing to the ERP; replacing data now would race with it."""


def ensure_live_stream_stopped(conn: psycopg.Connection, quiet_seconds: int = 30) -> None:
    """Refuses to go on if the live stream moved the clock in the last `quiet_seconds`."""
    ensure_sim_schema(conn)
    row = conn.execute(
        "SELECT extract(epoch FROM now() - live_heartbeat_at)::int FROM sim.clock"
    ).fetchone()
    if row is not None and row[0] is not None and row[0] < quiet_seconds:
        raise LiveStreamRunningError(
            f"the live stream is running (clock moved {row[0]} s ago); "
            "stop it first: docker compose stop event-generator"
        )


def write_clock(conn: psycopg.Connection, sim_time: int, live: bool = False) -> None:
    """Moves the clock; `live` marks a live tick (heartbeat), as opposed to a backfill."""
    conn.execute(
        "INSERT INTO sim.clock (id, sim_time, live_heartbeat_at)"
        " VALUES (1, to_timestamp(%(t)s), CASE WHEN %(live)s THEN now() END)"
        " ON CONFLICT (id) DO UPDATE SET sim_time = excluded.sim_time, updated_at = now(),"
        " live_heartbeat_at = excluded.live_heartbeat_at",
        {"t": sim_time, "live": live},
    )
