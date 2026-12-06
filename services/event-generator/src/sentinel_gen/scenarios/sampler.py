"""Draws concrete scenario instances from the templates, without overlap.

Two instances may share days only if they touch different regions or different categories,
so each anomaly has a single cause. A few calm days (the template's calm_days) follow every
instance before another one may touch the same regions and categories. The draw is
deterministic: the same seed, templates and market always give the same instances.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

import numpy as np

from sentinel_gen.calendar import Calendar
from sentinel_gen.config import CHANNELS, MarketConfig
from sentinel_gen.market import Market
from sentinel_gen.scenarios.directory import Directory
from sentinel_gen.scenarios.model import (
    SCENARIO_TYPES,
    Expected,
    Instance,
    Parameter,
    PathStep,
    Template,
    Value,
    Window,
)

ATTEMPTS = 200  # scopes drawn for one instance before giving up
MIN_CUSTOMERS = 5  # smallest group of points of sale a scenario may target
FAULT_METRICS = {"orders": "order_count", "order_lines": "units_sold"}


class SamplingError(RuntimeError):
    """The period is too short to place every instance without overlap."""


@dataclass(frozen=True)
class Period:
    """Where windows may fall: business and seasonal ones in [start, end), pipeline faults
    in [faults_from, faults_until), which must be live time (after the backfilled history)."""

    start: date
    end: date
    faults_from: date
    faults_until: date


@dataclass(frozen=True)
class Footprint:
    start: date  # first day the instance changes the data
    end: date  # end of its window plus the calm days that follow, exclusive
    regions: frozenset[int]
    categories: frozenset[int]

    def overlaps(self, other: Footprint) -> bool:
        return bool(
            self.start < other.end
            and other.start < self.end
            and self.regions & other.regions
            and self.categories & other.categories
        )


@dataclass(frozen=True)
class Draft:
    """A drawn instance before its window is placed."""

    description: str
    scope: dict[str, str]
    parameters: dict[str, Value]
    path: list[str]  # values of the template's dimension path, in order
    magnitude: float | None
    regions: frozenset[int]
    categories: frozenset[int]
    lead_days: int = 0  # the instance acts this many days before its window
    metric: str | None = None  # overrides the template's metric


class Sampler:
    def __init__(
        self,
        templates: dict[str, Template],
        config: MarketConfig,
        calendar: Calendar,
        market: Market,
        directory: Directory,
        period: Period,
        seed: int,
    ) -> None:
        self.templates = templates
        self.config = config
        self.calendar = calendar
        self.market = market
        self.directory = directory
        self.period = period
        self.rng = np.random.default_rng([seed, 14])
        self.all_regions = frozenset(int(r) for r in np.unique(market.customer_region))
        self.all_categories = frozenset(range(len(config.categories)))
        weights = np.array([c.weight for c in config.categories])
        self.category_weights = weights / weights.sum()
        self.placed: list[Footprint] = []
        self.draw: dict[str, Callable[[dict[str, Value]], Draft | None]] = {
            "stockout": self._stockout,
            "rep_departure": self._rep_departure,
            "price_increase": self._price_increase,
            "promo_end": self._promo_end,
            "delivery_delay": self._delivery_delay,
            "channel_competitor": self._channel_competitor,
            "returns_spike": self._returns_spike,
            "mix_shift": self._mix_shift,
            "pipeline_fault": self._pipeline_fault,
        }

    # --- Placement --------------------------------------------------------------------

    def sample(self, n: int) -> list[Instance]:
        """n instances, spread evenly over the types (the first types get the remainder)."""
        per_type = {t: n // len(SCENARIO_TYPES) for t in SCENARIO_TYPES}
        for t in SCENARIO_TYPES[: n % len(SCENARIO_TYPES)]:
            per_type[t] += 1
        instances = [
            self._seasonal(number) for number in range(1, per_type["seasonal_control"] + 1)
        ]
        # Round robin over the other types, so no type takes all the free time.
        others = [t for t in SCENARIO_TYPES if t != "seasonal_control"]
        for number in range(1, max(per_type.values()) + 1):
            for scenario_type in others:
                if number <= per_type[scenario_type]:
                    instances.append(self._place(scenario_type, number))
        return sorted(instances, key=lambda i: (i.window.start, i.id))

    def _place(self, scenario_type: str, number: int) -> Instance:
        template = self.templates[scenario_type]
        faults = scenario_type == "pipeline_fault"
        low = self.period.faults_from if faults else self.period.start
        high = self.period.faults_until if faults else self.period.end
        for _ in range(ATTEMPTS):
            draft = self.draw[scenario_type](self._parameters(template))
            if draft is None:
                continue
            duration = int(
                self.rng.integers(template.duration_days[0], template.duration_days[1] + 1)
            )
            first = low + timedelta(days=draft.lead_days)
            starts = [first + timedelta(days=d) for d in range((high - first).days - duration + 1)]
            # Any free start day is as likely as another: random tries would miss narrow gaps.
            free = [
                start
                for start in starts
                if self._free(self._window(start, duration), draft, template.calm_days)
            ]
            if free:
                window = self._window(free[int(self.rng.integers(len(free)))], duration)
                self._claim(window, draft, template.calm_days)
                return self._instance(template, number, window, draft)
        raise SamplingError(
            f"no room for {scenario_type} #{number} between {low} and {high}: "
            "lower --n or widen the period"
        )

    @staticmethod
    def _window(start: date, duration: int) -> Window:
        return Window(start=start, end=start + timedelta(days=duration))

    @staticmethod
    def _footprint(window: Window, draft: Draft, calm_days: int) -> Footprint:
        return Footprint(
            start=window.start - timedelta(days=draft.lead_days),
            end=window.end + timedelta(days=calm_days),
            regions=draft.regions,
            categories=draft.categories,
        )

    def _free(self, window: Window, draft: Draft, calm_days: int) -> bool:
        footprint = self._footprint(window, draft, calm_days)
        return not any(footprint.overlaps(other) for other in self.placed)

    def _claim(self, window: Window, draft: Draft, calm_days: int) -> None:
        self.placed.append(self._footprint(window, draft, calm_days))

    def _instance(self, template: Template, number: int, window: Window, draft: Draft) -> Instance:
        path = [
            PathStep(dimension=dimension, value=value)
            for dimension, value in zip(template.dimension_path, draft.path, strict=True)
        ]
        return Instance(
            id=f"{template.type}-{number:02d}",
            type=template.type,
            description=draft.description,
            window=window,
            scope=draft.scope,
            parameters=draft.parameters,
            expected=Expected(
                metric=draft.metric or template.metric,
                cause_type=template.cause_type,
                dimension_path=path,
                magnitude=None if draft.magnitude is None else round(draft.magnitude, 3),
            ),
        )

    def _parameters(self, template: Template) -> dict[str, Value]:
        return {name: self._value(spec) for name, spec in template.parameters.items()}

    def _value(self, spec: Parameter) -> Value:
        if spec.uniform is not None:
            return round(float(self.rng.uniform(*spec.uniform)), 2)
        if spec.integers is not None:
            return int(self.rng.integers(spec.integers[0], spec.integers[1] + 1))
        options = list(spec.choice)
        weights = np.array([spec.choice[o] for o in options])
        return options[int(self.rng.choice(len(options), p=weights / weights.sum()))]

    # --- Scopes -------------------------------------------------------------------------

    def _pick(self, values: list) -> object:
        return values[int(self.rng.integers(len(values)))]

    def _regions_of(self, customers: np.ndarray) -> frozenset[int]:
        return frozenset(int(r) for r in np.unique(self.market.customer_region[customers]))

    def _warehouse(self) -> tuple[str, np.ndarray]:
        """A warehouse code and the points of sale it serves."""
        warehouse = int(self._pick(sorted(self.directory.warehouses)))
        return self.directory.warehouses[warehouse], self.market.customer_warehouse == warehouse

    def _brand_in_category(self) -> tuple[str, str, int, np.ndarray] | None:
        """A brand and one of its categories: (brand, category, category index, products)."""
        brand = int(self._pick(sorted(self.directory.brands)))
        products = self.market.product_brand == brand
        categories = sorted({int(k) for k in self.market.product_category[products]})
        if not categories:
            return None
        k = int(self._pick(categories))
        return (
            self.directory.brands[brand],
            self.directory.categories[k + 1],
            k,
            products & (self.market.product_category == k),
        )

    def _units_change(self, brand: np.ndarray, removed: np.ndarray) -> float | None:
        """Relative change of a brand's units when `removed` products cannot be bought and
        customers pick another product of the same category instead. None if a whole
        category would be out of stock."""
        before = after = 0.0
        for k, weight in enumerate(self.category_weights):
            members = self.market.product_category == k
            gone = self.market.popularity[members & removed].sum()
            if gone >= 1 - 1e-9 and (members & removed).any():
                return None
            share = self.market.popularity[members & brand].sum()
            before += weight * share
            after += (
                weight
                * (share - self.market.popularity[members & brand & removed].sum())
                / (1 - gone)
            )
        return after / before - 1

    def _stockout(self, p: dict[str, Value]) -> Draft | None:
        code, served = self._warehouse()
        brand_id = int(self._pick(sorted(self.directory.brands)))
        brand = self.market.product_brand == brand_id
        if not brand.any():
            return None
        scope = {"warehouse": code, "brand": self.directory.brands[brand_id]}
        if p.pop("level") == "product":
            # The brand's best seller, so the stock-out shows at the brand level.
            score = self.market.popularity * self.category_weights[self.market.product_category]
            best = int(np.argmax(np.where(brand, score, -1)))
            removed = np.arange(self.market.products) == best
            scope["product"] = self.directory.products[int(self.market.product_ids[best])]
            what = f"{scope['product']}, a best seller of {scope['brand']},"
        else:
            removed = brand
            what = f"every {scope['brand']} product"
        change = self._units_change(brand, removed)
        if change is None:
            return None
        return Draft(
            description=f"{what} is out of stock at the {code} warehouse; "
            "its customers buy other products of the same category.",
            scope=scope,
            parameters=p,
            path=[code, scope["brand"]],
            magnitude=change,
            regions=self._regions_of(served),
            categories=frozenset(int(k) for k in np.unique(self.market.product_category[removed])),
        )

    def _rep_departure(self, p: dict[str, Value]) -> Draft | None:
        rep = int(self._pick(sorted(self.directory.sales_reps)))
        portfolio = self.market.customer_rep == rep
        if portfolio.sum() < MIN_CUSTOMERS:
            return None
        code = self.directory.sales_reps[rep]
        warehouse = self.directory.warehouses[self.directory.rep_warehouse[rep]]
        return Draft(
            description=f"Sales rep {code} left; nobody visits the {int(portfolio.sum())} "
            f"points of sale of the portfolio, which order {p['drop']:.0%} less.",
            scope={"sales_rep": code},
            parameters=p,
            path=[warehouse, code],
            magnitude=-float(p["drop"]),
            regions=self._regions_of(portfolio),
            categories=self.all_categories,
        )

    def _price_increase(self, p: dict[str, Value]) -> Draft | None:
        k = int(self._pick(sorted(self.all_categories)))
        name = self.directory.categories[k + 1]
        increase, elasticity = float(p["increase"]), float(p["elasticity"])
        return Draft(
            description=f"The list prices of {name} rise by {increase:.0%}; with a price "
            f"elasticity of {elasticity:.2f}, customers order fewer {name} lines.",
            scope={"category": name},
            parameters=p,
            path=[name],
            magnitude=(1 + increase) ** -elasticity - 1,
            regions=self.all_regions,
            categories=frozenset({k}),
        )

    def _promo_end(self, p: dict[str, Value]) -> Draft | None:
        picked = self._brand_in_category()
        if picked is None:
            return None
        brand, category, k, products = picked
        share = float(self.market.popularity[products].sum())
        uplift = self.config.demand.promotion_uplift
        promoted = uplift * share / (uplift * share + 1 - share)
        return Draft(
            description=f"A promotion of {p['discount_pct']}% on {brand} {category} ran for "
            f"{p['promotion_days']} days and ended; sales fall back from the promoted level.",
            scope={"brand": brand, "category": category},
            parameters=p,
            path=[category, brand],
            magnitude=share / promoted - 1,
            regions=self.all_regions,
            categories=frozenset({k}),
            lead_days=int(p["promotion_days"]),
        )

    def _delivery_delay(self, p: dict[str, Value]) -> Draft | None:
        code, served = self._warehouse()
        base = self.config.demand.lifecycle.late_delivery_rate
        late = max(base, float(p["late_share"]))
        return Draft(
            description=f"The {code} warehouse delivers {late:.0%} of its orders "
            f"{p['extra_days']} or more days late, and customers cancel more often.",
            scope={"warehouse": code},
            parameters=p,
            path=[code],
            magnitude=(1 - late) / (1 - base) - 1,
            regions=self._regions_of(served),
            categories=self.all_categories,
        )

    def _channel_competitor(self, p: dict[str, Value]) -> Draft | None:
        city = int(self._pick(sorted(self.directory.cities)))
        shops = (self.market.customer_city == city) & (
            self.market.customer_channel == CHANNELS.index("ECOMMERCE")
        )
        if shops.sum() < MIN_CUSTOMERS:
            return None
        name = self.directory.cities[city]
        region = self.directory.regions[self.directory.city_region[city]]
        return Draft(
            description=f"A new online competitor opens in {name}; e-commerce orders "
            f"there fall by {p['drop']:.0%}.",
            scope={"city": name},
            parameters=p,
            path=[region, name, "ECOMMERCE"],
            magnitude=-float(p["drop"]),
            regions=self._regions_of(shops),
            categories=self.all_categories,
        )

    def _returns_spike(self, p: dict[str, Value]) -> Draft | None:
        picked = self._brand_in_category()
        if picked is None:
            return None
        brand, category, k, _ = picked
        return Draft(
            description=f"A quality problem on {brand} {category}: {p['factor']:.1f} times "
            "more of it comes back.",
            scope={"brand": brand, "category": category},
            parameters=p,
            path=[category, brand],
            magnitude=float(p["factor"]) - 1,
            regions=self.all_regions,
            categories=frozenset({k}),
        )

    def _mix_shift(self, p: dict[str, Value]) -> Draft | None:
        region = int(self._pick(sorted(self.directory.regions)))
        losing, gaining = str(p.pop("from_channel")), str(p.pop("to_channel"))
        in_region = self.market.customer_region == region
        for channel in (losing, gaining):
            shops = in_region & (self.market.customer_channel == CHANNELS.index(channel))
            if shops.sum() < MIN_CUSTOMERS:
                return None
        code = self.directory.regions[region]
        return Draft(
            description=f"In {code}, {p['shift']:.0%} of the {losing} orders move to {gaining}.",
            scope={"region": code, "from_channel": losing, "to_channel": gaining},
            parameters=p,
            path=[code, losing],
            magnitude=-float(p["shift"]),
            regions=frozenset({region}),
            categories=self.all_categories,
        )

    def _pipeline_fault(self, p: dict[str, Value]) -> Draft | None:
        table = str(p.pop("table"))
        if p["mode"] == "pause":
            what = f"The ERP connector is paused: {table} changes reach Kafka only after it."
            magnitude = -1.0
        else:
            what = f"Every {table} change of the window is delivered twice to Kafka."
            magnitude = 1.0
        return Draft(
            description=what,
            scope={"table": table},
            parameters=p,
            path=[],
            magnitude=magnitude,
            regions=self.all_regions,
            categories=self.all_categories,
            metric=FAULT_METRICS[table],
        )

    # --- Seasonal controls ------------------------------------------------------------

    def _seasonal(self, number: int) -> Instance:
        template = self.templates["seasonal_control"]
        ramadan_days = template.duration_days[1]
        ramadans = [
            ("ramadan", self._window(start, ramadan_days)) for start, _ in self.calendar.ramadan
        ]

        def inside(candidates: list[tuple[str, Window]]) -> list[tuple[str, Window]]:
            period = self.period
            within = [
                c for c in candidates if period.start <= c[1].start and c[1].end <= period.end
            ]
            return [within[int(i)] for i in self.rng.permutation(len(within))]

        # Ramadan first: the strongest seasonal change, the one a detector most needs to know.
        for name, window in inside(ramadans) + inside(self._holidays()):
            label = name.replace("_", " ")
            draft = Draft(
                description=f"{label[0].upper()}{label[1:]}: the calendar, not an incident, "
                "explains the change.",
                scope={},
                parameters={"occasion": "_".join(name.lower().replace("'", "").split())},
                path=[],
                magnitude=None,
                regions=self.all_regions,
                categories=self.all_categories,
            )
            if self._free(window, draft, template.calm_days):
                self._claim(window, draft, template.calm_days)
                return self._instance(template, number, window, draft)
        raise SamplingError(f"no free holiday or Ramadan left for seasonal_control #{number}")

    def _holidays(self) -> list[tuple[str, Window]]:
        """Each run of consecutive days of the same holiday, as one window."""
        runs: list[tuple[str, Window]] = []
        for day in sorted(self.calendar.holidays):
            name = self.calendar.holidays[day]
            if runs and runs[-1][0] == name and runs[-1][1].end == day:
                runs[-1] = (name, Window(start=runs[-1][1].start, end=day + timedelta(days=1)))
            else:
                runs.append((name, Window(start=day, end=day + timedelta(days=1))))
        return runs
