"""Drives the live stream tick by tick on a real Postgres (Testcontainers), without waiting."""

import threading
import time
from datetime import UTC, date, datetime

import pytest

from sentinel_gen.calendar import load_calendar
from sentinel_gen.demand import HOUR, epoch
from sentinel_gen.history import backfill
from sentinel_gen.live import LiveOptions, LiveSimulator
from sentinel_gen.seed import seed
from sentinel_gen.simstate import LiveStreamRunningError, ensure_live_stream_stopped, read_clock

pytestmark = pytest.mark.integration

END = date(2026, 11, 2)  # the history ends on a Monday at 00:00 UTC (01:00 local)
LOCAL = 1 * HOUR  # UTC+1 outside Ramadan


@pytest.fixture
def erp(conn, config):
    seed(conn, config, seed_value=42, force=True)
    backfill(conn, config, load_calendar(), 42, 1, 0.05, END, force=True)
    return conn


def simulator(conn, config, **options):
    return LiveSimulator(conn, config, load_calendar(), LiveOptions(**options))


def run_ticks(sim, start, end, tick=60):
    """Runs ticks from start to end; returns created orders and expected orders."""
    created = expected = 0.0
    totals = {}
    for t0 in range(start, end, tick):
        result = sim.step(t0, min(t0 + tick, end))
        created += result.counts["order_created"]
        expected += result.expected_orders
        for kind, count in result.counts.items():
            totals[kind] = totals.get(kind, 0) + count
    return created, expected, totals


def consistent(conn):
    """Invariants every committed tick must keep."""
    return conn.execute(
        "SELECT"
        " (SELECT count(*) FROM erp.orders o WHERE NOT EXISTS"
        "   (SELECT 1 FROM erp.order_lines l WHERE l.order_id = o.id)),"
        " (SELECT count(*) FROM erp.orders o LEFT JOIN erp.deliveries d ON d.order_id = o.id"
        "   WHERE (o.confirmed_at IS NOT NULL) <> (d.id IS NOT NULL)),"
        " (SELECT count(*) FROM erp.orders o LEFT JOIN sim.order_schedule s ON s.order_id = o.id"
        "   WHERE (o.status IN ('PLACED', 'CONFIRMED', 'SHIPPED')) <> (s.order_id IS NOT NULL))"
    ).fetchone() == (0, 0, 0)


def test_the_live_stream_starts_where_the_history_ends(erp, config):
    sim = simulator(erp, config)
    assert sim.start_time() == epoch(END)
    assert consistent(erp)


def test_throughput_matches_the_target_over_ten_business_hours(erp, config):
    # Ten simulated hours at speed 60 are ten real minutes; here they run without waiting.
    sim = simulator(erp, config)
    start = sim.start_time()
    run_ticks(sim, start, epoch(END) + 7 * HOUR - LOCAL)  # until 07:00 local
    created, expected, _ = run_ticks(
        sim, epoch(END) + 7 * HOUR - LOCAL, epoch(END) + 17 * HOUR - LOCAL
    )
    assert expected > 300
    assert abs(created / expected - 1) <= 0.10
    assert consistent(erp)


def test_orders_move_through_their_lifecycle_and_stock_moves(erp, config):
    began = datetime.now(UTC)
    sim = simulator(erp, config)
    start = sim.start_time()
    _, _, totals = run_ticks(sim, start, start + 18 * HOUR, tick=300)
    assert totals["order_confirmed"] > 0
    assert totals["order_shipped"] > 0
    assert totals["order_delivered"] > 0
    assert totals["stock_movement"] > 0
    updated = erp.execute(
        "SELECT (SELECT count(*) FROM erp.orders WHERE updated_at >= %s AND status <> 'PLACED'),"
        " (SELECT count(*) FROM erp.inventory WHERE updated_at >= %s)",
        (began, began),
    ).fetchone()
    assert updated[0] > 0 and updated[1] > 0
    assert consistent(erp)


def test_a_restart_resumes_the_clock_without_gap_or_duplicate(erp, config):
    first = simulator(erp, config)
    start = first.start_time()
    run_ticks(first, start, start + 2 * HOUR)
    clock = read_clock(erp)
    assert clock == start + 2 * HOUR
    future = erp.execute(
        "SELECT count(*) FROM erp.orders WHERE placed_at >= to_timestamp(%s)", (clock,)
    ).fetchone()[0]
    assert future == 0  # nothing was written beyond the persisted clock
    second = simulator(erp, config)
    assert second.start_time() == clock
    run_ticks(second, clock, clock + HOUR)
    assert read_clock(erp) == clock + HOUR
    assert consistent(erp)


def test_late_events_carry_a_past_business_time(erp, config):
    sim = simulator(erp, config, late_ratio=0.5, max_lateness_seconds=2 * HOUR)
    start = epoch(END) + 9 * HOUR - LOCAL
    run_ticks(simulator(erp, config), sim.start_time(), start)
    before = erp.execute("SELECT max(created_at) FROM erp.orders").fetchone()[0]
    run_ticks(sim, start, start + HOUR)
    late = erp.execute(
        "SELECT count(*) FROM erp.orders WHERE created_at > %s AND placed_at < to_timestamp(%s)",
        (before, start),
    ).fetchone()[0]
    assert late > 0


def test_a_stop_request_ends_the_loop_quickly_without_partial_tick(erp, config):
    sim = simulator(erp, config, speed=3600, tick_seconds=0.05)
    stop = threading.Event()
    worker = threading.Thread(target=sim.run, args=(stop,))
    worker.start()
    time.sleep(1.5)
    asked = time.monotonic()
    stop.set()
    worker.join(timeout=5)
    assert not worker.is_alive()
    assert time.monotonic() - asked < 5
    assert read_clock(erp) > epoch(END)
    assert consistent(erp)


def test_replacing_data_is_refused_while_the_live_stream_runs(erp, config):
    ensure_live_stream_stopped(erp)  # right after a backfill: allowed
    sim = simulator(erp, config)
    start = sim.start_time()
    run_ticks(sim, start, start + 600)
    with pytest.raises(LiveStreamRunningError, match="stop it first"):
        ensure_live_stream_stopped(erp)
