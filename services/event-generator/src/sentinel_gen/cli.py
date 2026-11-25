"""Command-line interface: `sentinel-gen <command>`."""

from __future__ import annotations

import signal
import threading
from datetime import date
from pathlib import Path
from typing import Annotated

import typer
from prometheus_client import start_http_server

from sentinel_gen import db
from sentinel_gen.calendar import load_calendar
from sentinel_gen.config import DEFAULT_CONFIG, load_config
from sentinel_gen.history import ExistingHistoryError
from sentinel_gen.history import backfill as run_backfill
from sentinel_gen.live import LiveOptions, LiveSimulator, parse_duration
from sentinel_gen.logs import configure_logging
from sentinel_gen.seed import ExistingDataError
from sentinel_gen.seed import seed as seed_reference_data
from sentinel_gen.settings import Settings
from sentinel_gen.simstate import LiveStreamRunningError, ensure_live_stream_stopped

app = typer.Typer(help="Simulated ERP of Atlas Distribution.", no_args_is_help=True)

ConfigOption = Annotated[Path, typer.Option(help="Market configuration file.")]
SeedOption = Annotated[int, typer.Option(help="Random seed: the same seed gives the same data.")]


@app.callback()
def main() -> None:
    configure_logging()


@app.command()
def seed(
    seed: SeedOption = 42,
    force: Annotated[bool, typer.Option(help="Replace existing ERP data.")] = False,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Load the reference data: geography, warehouses, sales reps, customers, catalog, stock."""
    with db.connect(Settings()) as conn:
        try:
            if force:
                ensure_live_stream_stopped(conn)
            seed_reference_data(conn, load_config(config), seed, force)
        except (ExistingDataError, LiveStreamRunningError) as error:
            typer.echo(f"error: {error}", err=True)
            raise typer.Exit(code=1) from error


@app.command()
def backfill(
    months: Annotated[int, typer.Option(min=1, help="Months of history before --end.")] = 18,
    scale: Annotated[float, typer.Option(min=0.01, help="Multiplier of the order volume.")] = 1.0,
    end: Annotated[
        str | None, typer.Option(help="End of the history, exclusive (YYYY-MM-DD).")
    ] = None,
    seed: SeedOption = 42,
    force: Annotated[bool, typer.Option(help="Replace existing transactions.")] = False,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Generate the order history: prices, promotions, orders, deliveries and returns."""
    market_config = load_config(config)
    end_date = date.fromisoformat(end) if end else market_config.demand.history.end
    with db.connect(Settings()) as conn:
        try:
            if force:
                ensure_live_stream_stopped(conn)
            run_backfill(conn, market_config, load_calendar(), seed, months, scale, end_date, force)
        except (ExistingHistoryError, LiveStreamRunningError, ValueError, RuntimeError) as error:
            typer.echo(f"error: {error}", err=True)
            raise typer.Exit(code=1) from error


@app.command()
def live(
    speed: Annotated[float, typer.Option(min=0.1, help="Simulated seconds per real second.")] = 60,
    rate_scale: Annotated[float, typer.Option(min=0.0, help="Multiplier of the order rate.")] = 1.0,
    tick: Annotated[float, typer.Option(min=0.1, help="Real seconds between two ticks.")] = 1.0,
    late_ratio: Annotated[
        float, typer.Option(min=0.0, max=1.0, help="Share of orders with a past business time.")
    ] = 0.0,
    max_lateness: Annotated[str, typer.Option(help="Maximum lateness, e.g. 30m or 2h.")] = "2h",
    bootstrap: Annotated[
        bool, typer.Option(help="Seed and backfill an empty ERP before going live.")
    ] = False,
    bootstrap_scale: Annotated[float, typer.Option(min=0.01, help="Backfill volume.")] = 1.0,
    seed: SeedOption = 42,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Run the live stream: new orders, status changes, stock movements, prices, returns."""
    settings = Settings()
    market_config = load_config(config)
    calendar = load_calendar()
    start_http_server(settings.metrics_port)
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())
    with db.connect(settings) as conn:
        if bootstrap:
            if not db.table_has_rows(conn, "regions"):
                seed_reference_data(conn, market_config, seed, force=False)
            if not db.table_has_rows(conn, "orders"):
                end_date = market_config.demand.history.end
                run_backfill(
                    conn, market_config, calendar, seed, 18, bootstrap_scale, end_date, False
                )
        options = LiveOptions(
            speed=speed,
            rate_scale=rate_scale,
            tick_seconds=tick,
            late_ratio=late_ratio,
            max_lateness_seconds=parse_duration(max_lateness),
            seed=seed,
        )
        LiveSimulator(conn, market_config, calendar, options).run(stop)


@app.command()
def fingerprint() -> None:
    """Print a SHA-256 fingerprint of each ERP table's content."""
    with db.connect(Settings()) as conn:
        for table in db.ERP_TABLES:
            typer.echo(f"{table:<14} {db.fingerprint(conn, table)}")


if __name__ == "__main__":
    app()
