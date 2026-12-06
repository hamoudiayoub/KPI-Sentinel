"""Scenario injection on a real Postgres (Testcontainers): backfill and live stream."""

from datetime import date, datetime

import pytest

from sentinel_gen.calendar import load_calendar
from sentinel_gen.demand import HOUR
from sentinel_gen.history import backfill
from sentinel_gen.live import LiveOptions, LiveSimulator
from sentinel_gen.scenarios.model import Expected, Instance, Window
from sentinel_gen.seed import seed

pytestmark = pytest.mark.integration

END = date(2026, 11, 2)  # end of the backfilled history, where the live stream starts


def scenario(kind, start, end, scope, parameters):
    return Instance(
        id=f"{kind}-01",
        type=kind,
        description="test",
        window=Window(start=start, end=end),
        scope=scope,
        parameters=parameters,
        expected=Expected(
            metric="units_sold", cause_type="business", dimension_path=[], magnitude=0
        ),
    )


def product_ids(conn, where, *params):
    return {
        row[0]
        for row in conn.execute(
            "SELECT p.id FROM erp.products p JOIN erp.brands b ON b.id = p.brand_id"
            f" JOIN erp.categories c ON c.id = p.category_id WHERE {where}",
            params,
        )
    }


def changed_on(conn, day):
    return {r[0] for r in conn.execute(
        "SELECT product_id FROM erp.price_changes WHERE effective_from = %s", (day,)
    )}  # fmt: skip


def promotions(conn, starts, ends):
    return {r[0] for r in conn.execute(
        "SELECT product_id FROM erp.promotions WHERE starts_on = %s AND ends_on = %s"
        " AND channel IS NULL", (starts, ends),
    )}  # fmt: skip


def lines_of(conn, products, warehouse_code, since, until):
    return conn.execute(
        "SELECT count(*) FROM erp.order_lines l JOIN erp.orders o ON o.id = l.order_id"
        " JOIN erp.warehouses w ON w.id = o.warehouse_id WHERE w.code = %s"
        " AND l.product_id = ANY(%s) AND o.placed_at >= %s AND o.placed_at < %s",
        (warehouse_code, list(products), since, until),
    ).fetchone()[0]


def test_a_backfill_applies_its_scenarios_to_the_erp(conn, config):
    seed(conn, config, seed_value=42, force=True)
    instances = [
        scenario("stockout", date(2026, 10, 5), date(2026, 10, 12),
                 {"warehouse": "CAS", "brand": "Azura"}, {}),
        scenario("price_increase", date(2026, 10, 12), date(2026, 10, 19),
                 {"category": "Dairy"}, {"increase": 0.1, "elasticity": 1.5}),
        scenario("promo_end", date(2026, 10, 20), date(2026, 10, 27),
                 {"brand": "Tala Care", "category": "Personal care"},
                 {"discount_pct": 20, "promotion_days": 7}),
    ]  # fmt: skip
    totals = backfill(conn, config, load_calendar(), 42, 1, 0.3, END, True, instances)
    assert totals["scenarios"] == 3

    azura = product_ids(conn, "b.name = %s", "Azura")
    assert lines_of(conn, azura, "CAS", date(2026, 10, 5), date(2026, 10, 12)) == 0
    assert lines_of(conn, azura, "CAS", date(2026, 10, 12), date(2026, 10, 19)) > 0
    dairy = product_ids(conn, "c.name = %s", "Dairy")
    assert dairy <= changed_on(conn, date(2026, 10, 12))
    assert dairy <= changed_on(conn, date(2026, 10, 19))
    promoted = product_ids(conn, "b.name = %s AND c.name = %s", "Tala Care", "Personal care")
    assert promotions(conn, date(2026, 10, 13), date(2026, 10, 19)) == promoted


def test_the_live_stream_applies_scenarios_when_simulated_time_reaches_them(conn, config):
    seed(conn, config, seed_value=42, force=True)
    backfill(conn, config, load_calendar(), 42, 1, 0.05, END, True)
    instances = [
        scenario("stockout", date(2026, 11, 2), date(2026, 11, 4),
                 {"warehouse": "CAS", "brand": "Azura"}, {}),
        scenario("price_increase", date(2026, 11, 3), date(2026, 11, 4),
                 {"category": "Water"}, {"increase": 0.1, "elasticity": 1.5}),
        scenario("promo_end", date(2026, 11, 4), date(2026, 11, 5),
                 {"brand": "Tala Care", "category": "Personal care"},
                 {"discount_pct": 20, "promotion_days": 2}),
        # Over before the stream starts: it belongs to the history and is left alone.
        scenario("price_increase", date(2026, 10, 5), date(2026, 10, 12),
                 {"category": "Dairy"}, {"increase": 0.1, "elasticity": 1.5}),
    ]  # fmt: skip

    def simulate(until: datetime) -> LiveSimulator:
        sim = LiveSimulator(conn, config, load_calendar(), LiveOptions(rate_scale=0.3), instances)
        t = sim.start_time()
        while t < until.timestamp():
            sim.step(t, t + HOUR)
            t += HOUR
        return sim

    simulate(datetime.fromisoformat("2026-11-03T12:00:00+01:00"))
    azura = product_ids(conn, "b.name = %s", "Azura")
    stock = conn.execute(
        "SELECT max(quantity_on_hand) FROM erp.inventory i JOIN erp.warehouses w"
        " ON w.id = i.warehouse_id WHERE w.code = 'CAS' AND i.product_id = ANY(%s)",
        (list(azura),),
    ).fetchone()[0]
    assert stock == 0
    assert lines_of(conn, azura, "CAS", END, date(2026, 11, 4)) == 0
    assert lines_of(conn, azura, "TNG", END, date(2026, 11, 4)) > 0
    water = product_ids(conn, "c.name = %s", "Water")
    assert water <= changed_on(conn, date(2026, 11, 3))
    listed = dict(conn.execute("SELECT id, list_price FROM erp.products").fetchall())
    latest = dict(conn.execute(
        "SELECT DISTINCT ON (product_id) product_id, list_price FROM erp.price_changes"
        " ORDER BY product_id, effective_from DESC"
    ).fetchall())  # fmt: skip
    assert all(listed[p] == latest[p] for p in water)
    promoted = product_ids(conn, "b.name = %s AND c.name = %s", "Tala Care", "Personal care")
    assert promotions(conn, date(2026, 11, 2), date(2026, 11, 3)) == promoted
    assert not product_ids(conn, "c.name = %s", "Dairy") <= changed_on(conn, date(2026, 10, 5))

    # A restart replays nothing: the second simulator finds every change already written.
    counts = conn.execute(
        "SELECT (SELECT count(*) FROM erp.price_changes), (SELECT count(*) FROM erp.promotions)"
    ).fetchone()
    restarted = LiveSimulator(conn, config, load_calendar(), LiveOptions(rate_scale=0.0), instances)
    t = restarted.start_time()
    restarted.step(t, t + 60)
    assert (
        conn.execute(
            "SELECT (SELECT count(*) FROM erp.price_changes), (SELECT count(*) FROM erp.promotions)"
        ).fetchone()
        == counts
    )

    simulate(datetime.fromisoformat("2026-11-04T18:00:00+01:00"))
    assert water <= changed_on(conn, date(2026, 11, 4))  # the increase is withdrawn
    restocked = conn.execute(
        "SELECT count(*) FROM erp.inventory i JOIN erp.warehouses w ON w.id = i.warehouse_id"
        " WHERE w.code = 'CAS' AND i.product_id = ANY(%s) AND quantity_on_hand > 0",
        (list(azura),),
    ).fetchone()[0]
    assert restocked > 0
