"""How scenario instances bend the simulated business, day by day.

The generator applies the business types: they change order rates, baskets, deliveries,
returns, prices and promotions inside their window. `pipeline_fault` is applied to the CDC
pipeline by an operations script (infra/connect/pipeline_fault.py), and `seasonal_control`
changes nothing: the calendar already holds the season, the instance only labels it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta

import numpy as np

from sentinel_gen.config import CHANNELS, MarketConfig
from sentinel_gen.demand import DayEffects
from sentinel_gen.market import Market
from sentinel_gen.scenarios.directory import Directory
from sentinel_gen.scenarios.model import Instance

GENERATED_TYPES = frozenset(
    {
        "stockout",
        "rep_departure",
        "price_increase",
        "promo_end",
        "delivery_delay",
        "channel_competitor",
        "returns_spike",
        "mix_shift",
    }
)


@dataclass(frozen=True)
class Target:
    """Where an instance acts, as indexes into the market arrays."""

    customers: np.ndarray | None = None  # (C,) bool
    other_customers: np.ndarray | None = None  # (C,) bool, the receiving side of a shift
    products: np.ndarray | None = None  # product indexes
    warehouse: int | None = None  # warehouse id
    category: int | None = None  # category index
    shift_gain: float = 0.0  # order rate gained by the receiving side of a shift


@dataclass(frozen=True)
class PriceChange:
    day: date
    products: np.ndarray  # product indexes
    factor: float  # new price = old price x factor, rounded to 0.05 MAD


@dataclass(frozen=True)
class PlannedPromotion:
    products: np.ndarray  # product indexes
    starts_on: date
    ends_on: date  # inclusive, like erp.promotions
    discount_pct: float


@dataclass
class ScenarioPlan:
    """The generated instances, resolved against a market; the demand model asks it each day."""

    config: MarketConfig
    market: Market
    directory: Directory
    instances: list[Instance]
    _targets: list[tuple[Instance, Target]] = field(init=False)
    _cache: dict[date, DayEffects] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        generated = [i for i in self.instances if i.type in GENERATED_TYPES]
        self._targets = [
            (i, resolve(i, self.config, self.market, self.directory)) for i in generated
        ]
        self._neutral = DayEffects.neutral(self.config, self.market)

    def effects(self, day: date) -> DayEffects:
        active = [(i, t) for i, t in self._targets if i.window.contains(day)]
        if not active:
            return self._neutral
        if day not in self._cache:
            effects = DayEffects.neutral(self.config, self.market)
            for instance, target in active:
                APPLY[instance.type](effects, instance, target)
            self._cache[day] = effects
        return self._cache[day]

    def price_changes(self) -> list[PriceChange]:
        """A price increase starts with its window and is withdrawn when the window ends."""
        changes = []
        for instance, target in self._targets:
            if instance.type == "price_increase":
                factor = 1 + float(instance.parameters["increase"])
                changes.append(PriceChange(instance.window.start, target.products, factor))
                changes.append(PriceChange(instance.window.end, target.products, 1 / factor))
        return sorted(changes, key=lambda c: c.day)

    def promotions(self) -> list[PlannedPromotion]:
        """The promotion a promo_end instance ends: it runs up to the day before the window."""
        return [
            PlannedPromotion(
                products=target.products,
                starts_on=i.window.start - timedelta(days=int(i.parameters["promotion_days"])),
                ends_on=i.window.start - timedelta(days=1),
                discount_pct=float(i.parameters["discount_pct"]),
            )
            for i, target in self._targets
            if i.type == "promo_end"
        ]

    def stockouts(self, day: date) -> dict[int, np.ndarray]:
        """Product ids out of stock on `day`, by warehouse id."""
        result: dict[int, np.ndarray] = {}
        for warehouse, out in self.effects(day).unavailable.items():
            result[warehouse] = self.market.product_ids[out]
        return result


def resolve(
    instance: Instance, config: MarketConfig, market: Market, directory: Directory
) -> Target:
    scope = instance.scope
    brand_products = (
        market.product_brand == directory.brand_id(scope["brand"]) if "brand" in scope else None
    )
    category = directory.category_id(scope["category"]) - 1 if "category" in scope else None
    in_category = None if category is None else market.product_category == category
    match instance.type:
        case "stockout":
            if "product" in scope:
                ids = [directory.product_id(scope["product"])]
                products = np.flatnonzero(np.isin(market.product_ids, ids))
            else:
                products = np.flatnonzero(brand_products)
            for k in np.unique(market.product_category[products]):
                if np.isin(np.flatnonzero(market.product_category == k), products).all():
                    raise ValueError(f"{instance.id} leaves a whole category out of stock")
            return Target(products=products, warehouse=directory.warehouse_id(scope["warehouse"]))
        case "rep_departure":
            return Target(customers=market.customer_rep == directory.rep_id(scope["sales_rep"]))
        case "price_increase":
            return Target(products=np.flatnonzero(in_category), category=category)
        case "promo_end" | "returns_spike":
            return Target(products=np.flatnonzero(brand_products & in_category))
        case "delivery_delay":
            return Target(warehouse=directory.warehouse_id(scope["warehouse"]))
        case "channel_competitor":
            in_city = market.customer_city == directory.city_id(scope["city"])
            ecommerce = market.customer_channel == CHANNELS.index("ECOMMERCE")
            return Target(customers=in_city & ecommerce)
        case "mix_shift":
            in_region = market.customer_region == directory.region_id(scope["region"])
            losing = in_region & (market.customer_channel == CHANNELS.index(scope["from_channel"]))
            gaining = in_region & (market.customer_channel == CHANNELS.index(scope["to_channel"]))
            volume = order_volume(config, market)
            shift = float(instance.parameters["shift"])
            return Target(
                customers=losing,
                other_customers=gaining,
                shift_gain=shift * volume[losing].sum() / volume[gaining].sum(),
            )
    raise ValueError(f"{instance.type} is not applied by the generator")


def order_volume(config: MarketConfig, market: Market) -> np.ndarray:
    """(C,) usual orders per day of each point of sale, before calendar effects."""
    per_channel = np.array([config.channels[c].orders_per_day for c in CHANNELS])
    return per_channel[market.customer_channel] * market.customer_size


def _stockout(effects: DayEffects, instance: Instance, target: Target) -> None:
    out = effects.unavailable.setdefault(target.warehouse, np.zeros(len(effects.return_rate), bool))
    out[target.products] = True


def _rep_departure(effects: DayEffects, instance: Instance, target: Target) -> None:
    effects.order_rate[target.customers] *= 1 - float(instance.parameters["drop"])


def _price_increase(effects: DayEffects, instance: Instance, target: Target) -> None:
    increase = float(instance.parameters["increase"])
    elasticity = float(instance.parameters["elasticity"])
    effects.category_lines[target.category] *= (1 + increase) ** -elasticity


def _promo_end(effects: DayEffects, instance: Instance, target: Target) -> None:
    """The promotion itself is a catalog row (see ScenarioPlan.promotions); nothing else."""


def _delivery_delay(effects: DayEffects, instance: Instance, target: Target) -> None:
    w = target.warehouse
    effects.late_rate[w] = max(effects.late_rate[w], float(instance.parameters["late_share"]))
    effects.extra_delay_days[w] += int(instance.parameters["extra_days"])
    cancellation = float(instance.parameters["cancellation_rate"])
    effects.cancellation_rate[w] = max(effects.cancellation_rate[w], cancellation)


def _channel_competitor(effects: DayEffects, instance: Instance, target: Target) -> None:
    effects.order_rate[target.customers] *= 1 - float(instance.parameters["drop"])


def _returns_spike(effects: DayEffects, instance: Instance, target: Target) -> None:
    effects.return_rate[target.products] *= float(instance.parameters["factor"])


def _mix_shift(effects: DayEffects, instance: Instance, target: Target) -> None:
    effects.order_rate[target.customers] *= 1 - float(instance.parameters["shift"])
    effects.order_rate[target.other_customers] *= 1 + target.shift_gain


APPLY: dict[str, Callable[[DayEffects, Instance, Target], None]] = {
    "stockout": _stockout,
    "rep_departure": _rep_departure,
    "price_increase": _price_increase,
    "promo_end": _promo_end,
    "delivery_delay": _delivery_delay,
    "channel_competitor": _channel_competitor,
    "returns_spike": _returns_spike,
    "mix_shift": _mix_shift,
}
