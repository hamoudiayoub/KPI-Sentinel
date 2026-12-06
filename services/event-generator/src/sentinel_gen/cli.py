"""Command-line interface: `sentinel-gen <command>`."""

from __future__ import annotations

import signal
import threading
from datetime import date, timedelta
from pathlib import Path
from typing import Annotated

import typer
from prometheus_client import start_http_server

from sentinel_gen import db
from sentinel_gen.calendar import load_calendar
from sentinel_gen.config import DEFAULT_CONFIG, load_config
from sentinel_gen.history import ExistingHistoryError, months_before
from sentinel_gen.history import backfill as run_backfill
from sentinel_gen.live import LiveOptions, LiveSimulator, parse_duration
from sentinel_gen.logs import configure_logging
from sentinel_gen.market import market_from_reference
from sentinel_gen.reference import generate_reference_data
from sentinel_gen.scenarios.directory import directory_from_reference
from sentinel_gen.scenarios.model import (
    GROUND_TRUTH_DIR,
    TEMPLATES_DIR,
    Instance,
    load_instances,
    load_templates,
    run_id,
    save_instances,
    write_ground_truth,
)
from sentinel_gen.scenarios.sampler import Period, Sampler, SamplingError
from sentinel_gen.seed import ExistingDataError
from sentinel_gen.seed import seed as seed_reference_data
from sentinel_gen.settings import Settings
from sentinel_gen.simstate import LiveStreamRunningError, ensure_live_stream_stopped

app = typer.Typer(help="Simulated ERP of Atlas Distribution.", no_args_is_help=True)
scenarios_app = typer.Typer(help="Anomaly scenarios with a known cause.", no_args_is_help=True)
app.add_typer(scenarios_app, name="scenarios")

ConfigOption = Annotated[Path, typer.Option(help="Market configuration file.")]
SeedOption = Annotated[int, typer.Option(help="Random seed: the same seed gives the same data.")]
ScenariosOption = Annotated[
    Path | None, typer.Option(help="Folder of scenario instances to apply (scenarios sample).")
]
GroundTruthOption = Annotated[
    Path, typer.Option(help="Where the ground truth of the applied scenarios is written.")
]


def _scenarios(folder: Path | None, ground_truth: Path) -> list[Instance]:
    """Loads the instances to apply and writes their ground truth, once per set."""
    if folder is None:
        return []
    instances = load_instances(folder)
    written = write_ground_truth(instances, ground_truth)
    typer.echo(f"{len(instances)} scenarios, ground truth in {written}")
    return instances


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
    scenarios: ScenariosOption = None,
    ground_truth: GroundTruthOption = GROUND_TRUTH_DIR,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Generate the order history: prices, promotions, orders, deliveries and returns."""
    market_config = load_config(config)
    end_date = date.fromisoformat(end) if end else market_config.demand.history.end
    instances = _scenarios(scenarios, ground_truth)
    with db.connect(Settings()) as conn:
        try:
            if force:
                ensure_live_stream_stopped(conn)
            run_backfill(
                conn,
                market_config,
                load_calendar(),
                seed,
                months,
                scale,
                end_date,
                force,
                instances,
            )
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
    scenarios: ScenariosOption = None,
    ground_truth: GroundTruthOption = GROUND_TRUTH_DIR,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Run the live stream: new orders, status changes, stock movements, prices, returns."""
    settings = Settings()
    market_config = load_config(config)
    calendar = load_calendar()
    instances = _scenarios(scenarios, ground_truth)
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
        LiveSimulator(conn, market_config, calendar, options, instances).run(stop)


@scenarios_app.command()
def sample(
    out: Annotated[Path, typer.Option(help="Folder the instances are written to.")],
    n: Annotated[int, typer.Option(min=1, help="Number of instances, spread over the types.")] = 50,
    seed: Annotated[int, typer.Option(help="Seed of the draw.")] = 7,
    market_seed: Annotated[
        int, typer.Option(help="Seed of the reference data the scenarios will be applied to.")
    ] = 42,
    months: Annotated[int, typer.Option(min=1, help="Months of backfilled history.")] = 18,
    end: Annotated[
        str | None, typer.Option(help="End of the history, exclusive (YYYY-MM-DD).")
    ] = None,
    warmup_days: Annotated[
        int, typer.Option(min=0, help="Days at the start of the history left without anomaly.")
    ] = 56,
    live_days: Annotated[
        int, typer.Option(min=1, help="Days of live stream after the history for pipeline faults.")
    ] = 21,
    templates: Annotated[Path, typer.Option(help="Folder of scenario templates.")] = TEMPLATES_DIR,
    force: Annotated[bool, typer.Option(help="Replace the instances already in --out.")] = False,
    config: ConfigOption = DEFAULT_CONFIG,
) -> None:
    """Draw concrete scenario instances with non-overlapping windows and scopes."""
    market_config = load_config(config)
    history_end = date.fromisoformat(end) if end else market_config.demand.history.end
    existing = sorted(out.glob("*.json"))
    if existing and not force:
        typer.echo(f"error: {out} already holds {len(existing)} instances; use --force", err=True)
        raise typer.Exit(code=1)
    data = generate_reference_data(market_config, market_seed)
    period = Period(
        start=months_before(history_end, months) + timedelta(days=warmup_days),
        end=history_end,
        faults_from=history_end,
        faults_until=history_end + timedelta(days=live_days),
    )
    sampler = Sampler(
        load_templates(templates),
        market_config,
        load_calendar(),
        market_from_reference(market_config, data, market_seed),
        directory_from_reference(data),
        period,
        seed,
    )
    try:
        instances = sampler.sample(n)
    except SamplingError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(code=1) from error
    for path in existing:
        path.unlink()
    save_instances(instances, out)
    typer.echo(f"{len(instances)} instances in {out} (run id {run_id(instances)})")


@app.command()
def fingerprint() -> None:
    """Print a SHA-256 fingerprint of each ERP table's content."""
    with db.connect(Settings()) as conn:
        for table in db.ERP_TABLES:
            typer.echo(f"{table:<14} {db.fingerprint(conn, table)}")


if __name__ == "__main__":
    app()
