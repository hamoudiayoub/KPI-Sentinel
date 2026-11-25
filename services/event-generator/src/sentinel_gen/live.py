"""Live stream: the simulated ERP keeps running, one transaction per tick.

A tick covers the simulated interval [t0, t1). In one transaction it applies the lifecycle
steps that fall due (confirmation, cancellation, shipping with its stock movements, delivery,
returns), restocks, sometimes changes a price or starts a promotion, creates the new orders,
and moves the persisted clock to t1. A restart therefore resumes exactly at t1: no gap,
no duplicate, and a stop never leaves a partial tick behind.
"""

from __future__ import annotations

import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta

import numpy as np
import psycopg
from prometheus_client import Counter, Gauge, Histogram

from sentinel_gen import db
from sentinel_gen.calendar import Calendar
from sentinel_gen.config import CHANNELS, MarketConfig
from sentinel_gen.demand import (
    DAY,
    HOUR,
    RETURN_REASON_WEIGHTS,
    RETURN_REASONS,
    DemandModel,
    Promotions,
    cents,
    epoch,
    to_date,
    to_iso,
)
from sentinel_gen.logs import log
from sentinel_gen.market import Market, load_market
from sentinel_gen.simstate import ensure_sim_schema, read_clock, write_clock

logger = logging.getLogger(__name__)

EVENTS = Counter("sentinel_gen_events", "ERP events written by the live stream", ["type"])
EXPECTED_ORDERS = Counter(
    "sentinel_gen_expected_orders", "Orders the demand model expects (live stream target)"
)
SIM_CLOCK = Gauge("sentinel_gen_sim_clock_seconds", "Simulated time, seconds since the epoch")
TICK_DURATION = Histogram("sentinel_gen_tick_duration_seconds", "Duration of one live tick")

ORDER_COLUMNS = (
    "id", "customer_id", "sales_rep_id", "warehouse_id", "channel", "status", "placed_at",
)  # fmt: skip
LINE_COLUMNS = (
    "order_id", "line_number", "product_id", "promotion_id", "quantity", "unit_price",
    "gross_amount", "discount_amount",
)  # fmt: skip
SCHEDULE_COLUMNS = (
    "order_id", "confirm_at", "cancel_at", "ship_at", "deliver_at", "promised_on",
    "delivered_units",
)  # fmt: skip


def parse_duration(text: str) -> int:
    """'90s', '30m', '2h' or '1d' to seconds."""
    units = {"s": 1, "m": 60, "h": HOUR, "d": DAY}
    if not text or text[-1] not in units or not text[:-1].isdigit():
        raise ValueError(f"invalid duration {text!r}: use a number followed by s, m, h or d")
    return int(text[:-1]) * units[text[-1]]


def _normal_cdf(x: float, mean: float, sd: float) -> float:
    return 0.5 * (1 + math.erf((x - mean) / (sd * math.sqrt(2))))


def intraday_share(calendar: Calendar, day: date, hour_from: float, hour_to: float) -> float:
    """Share of a day's orders placed between two local hours.

    Mirrors DemandModel.place_times: two normal waves, clipped to business hours.
    """
    if calendar.is_ramadan(day):
        waves, low, high = ((0.5, 21.5, 1.0), (0.5, 11.5, 1.5)), 8.0, 23.9
    else:
        waves, low, high = ((0.3, 16.0, 1.5), (0.7, 10.5, 1.5)), 7.0, 20.9

    def clipped_cdf(hour: float) -> float:
        if hour <= low:
            return 0.0
        if hour > high:
            return 1.0
        return sum(w * _normal_cdf(hour, m, s) for w, m, s in waves)

    return max(0.0, clipped_cdf(hour_to) - clipped_cdf(hour_from))


@dataclass
class LiveOptions:
    speed: float = 60.0  # simulated seconds per real second
    rate_scale: float = 1.0
    tick_seconds: float = 1.0
    late_ratio: float = 0.0
    max_lateness_seconds: int = 2 * HOUR
    seed: int = 42


@dataclass
class TickResult:
    counts: dict[str, int] = field(default_factory=dict)
    expected_orders: float = 0.0


class LiveSimulator:
    def __init__(
        self,
        conn: psycopg.Connection,
        config: MarketConfig,
        calendar: Calendar,
        options: LiveOptions,
    ) -> None:
        self.conn = conn
        self.config = config
        self.calendar = calendar
        self.options = options
        ensure_sim_schema(conn)
        self.market: Market = load_market(conn, config, options.seed)
        self.model = DemandModel(config, calendar, self.market)
        self.product_index = {int(p): i for i, p in enumerate(self.market.product_ids)}
        self._cache_day: date | None = None
        self._prices = self.market.product_price_cents.copy()
        self._promotions = Promotions.none(self.market.products)

    # --- Clock ------------------------------------------------------------------------

    def start_time(self) -> int:
        """Resume from the persisted clock, or start at the end of the configured history."""
        clock = read_clock(self.conn)
        if clock is None:
            clock = epoch(self.config.demand.history.end)
            with self.conn.transaction():
                write_clock(self.conn, clock)
        return clock

    def local_day(self, ts: int) -> date:
        return datetime.fromtimestamp(ts + self.calendar.utc_offset_hours * HOUR, UTC).date()

    # --- Demand -------------------------------------------------------------------------

    def day_shock(self, day: date) -> float:
        shape = self.config.demand.market_shock_shape
        return float(
            np.random.default_rng([self.options.seed, 5, day.toordinal()]).gamma(shape, 1 / shape)
        )

    def segments(self, t0: int, t1: int) -> list[tuple[date, int, int, float]]:
        """Splits [t0, t1) by local day: (day, start, end, expected orders)."""
        result = []
        day = self.local_day(t0) - timedelta(days=1)
        while True:
            start = epoch(day) - self.calendar.utc_offset(day) * HOUR
            if start >= t1:
                break
            a, b = max(t0, start), min(t1, start + DAY)
            if a < b:
                share = intraday_share(self.calendar, day, (a - start) / HOUR, (b - start) / HOUR)
                rates = self.model.order_rates(day).sum()
                expected = rates * share * self.day_shock(day) * self.options.rate_scale
                result.append((day, a, b, float(expected)))
            day += timedelta(days=1)
        return result

    def refresh_catalog(self, day: date) -> None:
        """Current prices and the promotions in effect on `day`, from the ERP."""
        prices = dict(
            self.conn.execute("SELECT id, (list_price * 100)::bigint FROM erp.products").fetchall()
        )
        self._prices = np.array([prices[int(p)] for p in self.market.product_ids], dtype=np.int64)
        promotions = Promotions.none(self.market.products)
        rows = self.conn.execute(
            "SELECT id, product_id, channel, discount_pct FROM erp.promotions "
            "WHERE starts_on <= %s AND ends_on >= %s ORDER BY id",
            (day, day),
        ).fetchall()
        for promotion_id, product_id, channel, pct in rows:
            index = self.product_index.get(int(product_id))
            if index is None:
                continue
            channels = range(len(CHANNELS)) if channel is None else [CHANNELS.index(channel)]
            for c in channels:
                if float(pct) > promotions.pct[c, index]:
                    promotions.pct[c, index] = float(pct)
                    promotions.promotion_id[c, index] = promotion_id
        self._promotions = promotions
        self._cache_day = day

    # --- One tick ---------------------------------------------------------------------

    def step(self, t0: int, t1: int) -> TickResult:
        result = TickResult()
        rng = np.random.default_rng([self.options.seed, 6, t0])
        with self.conn.transaction():
            counts = result.counts
            counts.update(self._apply_lifecycle(rng, t1))
            counts["return_created"] = self._apply_returns(t1)
            counts["restock"] = self._restock(t1 - t0)
            counts.update(self._catalog_changes(rng, t0, t1))
            orders, lines, expected = self._new_orders(rng, t0, t1)
            counts["order_created"], counts["order_line_created"] = orders, lines
            result.expected_orders = expected
            write_clock(self.conn, t1, live=True)
        for kind, count in result.counts.items():
            if count:
                EVENTS.labels(type=kind).inc(count)
        EXPECTED_ORDERS.inc(result.expected_orders)
        SIM_CLOCK.set(t1)
        return result

    def _apply_lifecycle(self, rng: np.random.Generator, t1: int) -> dict[str, int]:
        cur = self.conn.cursor()
        due = {"t1": datetime.fromtimestamp(t1, UTC)}
        cur.execute(
            "WITH confirmed AS ("
            " UPDATE erp.orders o SET status = 'CONFIRMED', confirmed_at = s.confirm_at"
            " FROM sim.order_schedule s"
            " WHERE s.order_id = o.id AND o.status = 'PLACED' AND s.confirm_at < %(t1)s"
            " RETURNING o.id, o.warehouse_id, s.promised_on)"
            " INSERT INTO erp.deliveries (order_id, warehouse_id, promised_on, status)"
            " SELECT id, warehouse_id, promised_on, 'SCHEDULED' FROM confirmed",
            due,
        )
        confirmed = cur.rowcount
        cancelled = [
            row[0]
            for row in cur.execute(
                "UPDATE erp.orders o SET status = 'CANCELLED', cancelled_at = s.cancel_at"
                " FROM sim.order_schedule s WHERE s.order_id = o.id"
                " AND o.status IN ('PLACED', 'CONFIRMED') AND s.cancel_at < %(t1)s RETURNING o.id",
                due,
            )
        ]
        if cancelled:
            cur.execute(
                "UPDATE erp.deliveries SET status = 'FAILED' WHERE order_id = ANY(%s)", (cancelled,)
            )
        shipped = [
            row[0]
            for row in cur.execute(
                "UPDATE erp.orders o SET status = 'SHIPPED', shipped_at = s.ship_at"
                " FROM sim.order_schedule s WHERE s.order_id = o.id"
                " AND o.status = 'CONFIRMED' AND s.ship_at < %(t1)s RETURNING o.id",
                due,
            )
        ]
        stock_movements = 0
        if shipped:
            cur.execute(
                "UPDATE erp.deliveries d SET status = 'IN_TRANSIT', shipped_at = o.shipped_at"
                " FROM erp.orders o WHERE o.id = d.order_id AND d.order_id = ANY(%s)",
                (shipped,),
            )
            cur.execute(
                "UPDATE erp.inventory i"
                " SET quantity_on_hand = greatest(0, i.quantity_on_hand - x.units)"
                " FROM (SELECT o.warehouse_id, l.product_id, sum(l.quantity)::int AS units"
                "       FROM erp.orders o JOIN erp.order_lines l ON l.order_id = o.id"
                "       WHERE o.id = ANY(%s) GROUP BY 1, 2) x"
                " WHERE i.warehouse_id = x.warehouse_id AND i.product_id = x.product_id",
                (shipped,),
            )
            stock_movements = cur.rowcount
        delivered = [
            row[0]
            for row in cur.execute(
                "UPDATE erp.orders o SET status = 'DELIVERED', delivered_at = s.deliver_at"
                " FROM sim.order_schedule s WHERE s.order_id = o.id"
                " AND o.status = 'SHIPPED' AND s.deliver_at < %(t1)s RETURNING o.id",
                due,
            )
        ]
        if delivered:
            cur.execute(
                "UPDATE erp.deliveries d SET status = 'DELIVERED', delivered_at = s.deliver_at,"
                " delivered_units = s.delivered_units FROM sim.order_schedule s"
                " WHERE s.order_id = d.order_id AND d.order_id = ANY(%s)",
                (delivered,),
            )
            self._decide_returns(rng, delivered)
        cur.execute(
            "DELETE FROM sim.order_schedule s USING erp.orders o"
            " WHERE o.id = s.order_id AND o.status IN ('DELIVERED', 'CANCELLED')"
        )
        return {
            "order_confirmed": confirmed,
            "order_cancelled": len(cancelled),
            "order_shipped": len(shipped),
            "stock_movement": stock_movements,
            "order_delivered": len(delivered),
        }

    def _decide_returns(self, rng: np.random.Generator, orders: list[uuid.UUID]) -> None:
        lines = self.conn.execute(
            "SELECT l.order_id, l.product_id, l.quantity, l.gross_amount - l.discount_amount,"
            " extract(epoch FROM o.delivered_at)::bigint"
            " FROM erp.order_lines l JOIN erp.orders o ON o.id = l.order_id"
            " WHERE l.order_id = ANY(%s) ORDER BY l.order_id, l.line_number",
            (orders,),
        ).fetchall()
        rate = self.config.demand.lifecycle.return_rate
        pending = []
        for order_id, product_id, quantity, net, delivered_at in lines:
            if rng.random() >= rate:
                continue
            returned = max(1, int(rng.binomial(quantity, 0.3)))
            amount = round(float(net) * 100) // quantity * returned
            reason = RETURN_REASONS[rng.choice(len(RETURN_REASONS), p=RETURN_REASON_WEIGHTS)]
            return_at = delivered_at + int(rng.integers(DAY, 10 * DAY))
            pending.append(
                (order_id, product_id, returned, cents(np.array([amount]))[0], reason,
                 datetime.fromtimestamp(return_at, UTC))
            )  # fmt: skip
        if pending:
            db.copy_rows(
                self.conn, "pending_returns",
                ("order_id", "product_id", "quantity", "amount", "reason", "return_at"),
                pending, schema="sim",
            )  # fmt: skip

    def _apply_returns(self, t1: int) -> int:
        cur = self.conn.execute(
            "WITH due AS (DELETE FROM sim.pending_returns WHERE return_at < %s"
            " RETURNING order_id, product_id, quantity, amount, reason, return_at)"
            " INSERT INTO erp.returns (order_id, product_id, quantity, amount, reason, returned_at)"
            " SELECT order_id, product_id, quantity, amount, reason, return_at FROM due"
            " ORDER BY return_at",
            (datetime.fromtimestamp(t1, UTC),),
        )
        return cur.rowcount

    def _restock(self, seconds: int) -> int:
        """Low stock is replenished after about six simulated hours on average."""
        probability = min(1.0, seconds / (6 * HOUR))
        cur = self.conn.execute(
            "UPDATE erp.inventory SET quantity_on_hand = quantity_on_hand"
            " + 500 + floor(random() * 1000)::int"
            " WHERE quantity_on_hand < reorder_point AND random() < %s",
            (probability,),
        )
        return cur.rowcount

    def _catalog_changes(self, rng: np.random.Generator, t0: int, t1: int) -> dict[str, int]:
        """Occasional price increases and new promotions, at the history's average pace."""
        day = self.local_day(t0)
        fraction = (t1 - t0) / DAY
        history = self.config.demand.history
        price_rate = history.price_increases_per_product * self.market.products / 365
        promotion_rate = history.promotions_per_month * 12 / 365
        price_changes = promotions = 0
        for _ in range(int(rng.poisson(price_rate * fraction))):
            index = int(rng.integers(self.market.products))
            price = int(round(self._prices[index] * float(rng.uniform(1.02, 1.08)) / 5) * 5)
            product_id = int(self.market.product_ids[index])
            inserted = self.conn.execute(
                "INSERT INTO erp.price_changes (product_id, effective_from, list_price)"
                " VALUES (%s, %s, %s) ON CONFLICT (product_id, effective_from) DO NOTHING",
                (product_id, day, cents(np.array([price]))[0]),
            ).rowcount
            if inserted:
                self.conn.execute(
                    "UPDATE erp.products SET list_price = %s WHERE id = %s",
                    (cents(np.array([price]))[0], product_id),
                )
                self._prices[index] = price
                price_changes += 1
        popularity = self.market.popularity / self.market.popularity.sum()
        for _ in range(int(rng.poisson(promotion_rate * fraction))):
            index = int(rng.choice(self.market.products, p=popularity))
            channel = str(rng.choice(CHANNELS)) if rng.random() < 0.3 else None
            self.conn.execute(
                "INSERT INTO erp.promotions (product_id, channel, starts_on, ends_on, discount_pct)"
                " VALUES (%s, %s, %s, %s, %s)",
                (
                    int(self.market.product_ids[index]),
                    channel,
                    day,
                    day + timedelta(days=int(rng.integers(7, 22))),
                    float(rng.choice([5, 10, 15, 20])),
                ),
            )
            promotions += 1
        if promotions or self._cache_day != day:
            self.refresh_catalog(day)
        return {"price_change": price_changes, "promotion_created": promotions}

    def _new_orders(self, rng: np.random.Generator, t0: int, t1: int) -> tuple[int, int, float]:
        orders = lines = 0
        expected_total = 0.0
        for day, a, b, expected in self.segments(t0, t1):
            expected_total += expected
            count = int(rng.poisson(expected))
            if not count:
                continue
            rates = self.model.order_rates(day)
            customers = rng.choice(self.market.customers, size=count, p=rates / rates.sum())
            placed = np.sort(rng.integers(a, b, count))
            late = rng.random(count) < self.options.late_ratio
            if late.any():
                lateness = rng.integers(1, self.options.max_lateness_seconds + 1, int(late.sum()))
                placed[late] = t1 - lateness
            orders_written, lines_written = self._write_orders(rng, day, customers, placed)
            orders += orders_written
            lines += lines_written
        return orders, lines, expected_total

    def _write_orders(
        self, rng: np.random.Generator, day: date, customers: np.ndarray, placed: np.ndarray
    ) -> tuple[int, int]:
        market = self.market
        channels = market.customer_channel[customers]
        basket = self.model.basket(rng, day, channels, self._prices, self._promotions)
        schedule = self.model.lifecycle(rng, placed, market.customer_lead_days[customers])
        order_ids = [uuid.UUID(bytes=rng.bytes(16), version=4) for _ in customers]
        placed_iso = to_iso(placed)
        order_rows = [
            (
                order_ids[i], int(market.customer_ids[c]), int(market.customer_rep[c]) or None,
                int(market.customer_warehouse[c]), CHANNELS[channels[i]], "PLACED", placed_iso[i],
            )
            for i, c in enumerate(customers)
        ]  # fmt: skip
        unit, gross, discount = (
            cents(basket.unit_price_cents), cents(basket.gross_cents), cents(basket.discount_cents),
        )  # fmt: skip
        product_ids = market.product_ids[basket.product]
        line_rows = [
            (
                order_ids[basket.order[j]], int(basket.line_number[j]), int(product_ids[j]),
                int(basket.promotion_id[j]) or None, int(basket.quantity[j]), unit[j], gross[j],
                discount[j],
            )
            for j in range(len(basket.order))
        ]  # fmt: skip
        units = np.bincount(basket.order, weights=basket.quantity, minlength=len(customers))
        delivered_units = np.floor(units * schedule.delivered_fraction).astype(np.int64)
        promised = to_date(schedule.promised_on)
        steps = {
            name: to_iso(getattr(schedule, name))
            for name in ("confirmed_at", "cancelled_at", "shipped_at", "delivered_at")
        }
        schedule_rows = [
            (
                order_ids[i], steps["confirmed_at"][i], steps["cancelled_at"][i],
                steps["shipped_at"][i], steps["delivered_at"][i], promised[i],
                int(delivered_units[i]),
            )
            for i in range(len(customers))
        ]  # fmt: skip
        db.copy_rows(self.conn, "orders", ORDER_COLUMNS, order_rows)
        db.copy_rows(self.conn, "order_lines", LINE_COLUMNS, line_rows)
        db.copy_rows(self.conn, "order_schedule", SCHEDULE_COLUMNS, schedule_rows, schema="sim")
        return len(order_rows), len(line_rows)

    # --- Real-time loop -------------------------------------------------------------

    def run(self, stop: threading.Event) -> None:
        sim_time = self.start_time()
        SIM_CLOCK.set(sim_time)
        log(logger, "live stream started", sim_time=datetime.fromtimestamp(sim_time, UTC),
            speed=self.options.speed, rate_scale=self.options.rate_scale)  # fmt: skip
        last = time.monotonic()
        last_report = last
        totals: dict[str, int] = {}
        while not stop.wait(self.options.tick_seconds):
            now = time.monotonic()
            target = sim_time + round((now - last) * self.options.speed)
            last = now
            if target <= sim_time:
                continue
            with TICK_DURATION.time():
                result = self.step(sim_time, target)
            sim_time = target
            for kind, count in result.counts.items():
                totals[kind] = totals.get(kind, 0) + count
            if now - last_report >= 60:
                log(logger, "live stream progress",
                    sim_time=datetime.fromtimestamp(sim_time, UTC), **totals)  # fmt: skip
                totals.clear()
                last_report = now
        log(logger, "live stream stopped", sim_time=datetime.fromtimestamp(sim_time, UTC))
