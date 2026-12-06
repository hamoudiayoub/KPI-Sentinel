"""Tests of the scenario injection, in memory (no database).

Sampling: the 50 instances are schema-valid, do not overlap, and the same seed gives the
same instances and ground truth. Effects: each type is applied to a short history and
compared with the same history without it.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, timedelta

import numpy as np
import pytest
import yaml
from jsonschema import Draft202012Validator, FormatChecker

from sentinel_gen.calendar import load_calendar
from sentinel_gen.history import generate_history, months_before, plan_prices, plan_promotions
from sentinel_gen.market import market_from_reference
from sentinel_gen.reference import generate_reference_data
from sentinel_gen.scenarios.directory import directory_from_reference
from sentinel_gen.scenarios.effects import ScenarioPlan, resolve
from sentinel_gen.scenarios.model import (
    REPO_ROOT,
    SCENARIO_TYPES,
    Expected,
    Instance,
    Window,
    load_instances,
    load_templates,
    run_id,
    save_instances,
    write_ground_truth,
)
from sentinel_gen.scenarios.sampler import Period, Sampler

SEED = 42
SCHEMA = json.loads(
    (REPO_ROOT / "evaluation" / "scenarios" / "scenario.schema.json").read_text(encoding="utf-8")
)
METRICS = REPO_ROOT / "semantic" / "metrics"

# Effects are checked on a quiet spring period: no Ramadan, Eid or public holiday in the window.
START, END = date(2026, 4, 1), date(2026, 5, 11)
WINDOW = Window(start=date(2026, 4, 13), end=date(2026, 4, 27))


@pytest.fixture(scope="module")
def calendar():
    return load_calendar()


@pytest.fixture(scope="module")
def reference(config):
    return generate_reference_data(config, SEED)


@pytest.fixture(scope="module")
def market(config, reference):
    return market_from_reference(config, reference, SEED)


@pytest.fixture(scope="module")
def directory(reference):
    return directory_from_reference(reference)


# --- Sampling -----------------------------------------------------------------------------


def period(config) -> Period:
    end = config.demand.history.end
    return Period(
        start=months_before(end, 18) + timedelta(days=56),
        end=end,
        faults_from=end,
        faults_until=end + timedelta(days=21),
    )


def sample(config, calendar, market, directory, seed=7, n=50):
    sampler = Sampler(load_templates(), config, calendar, market, directory, period(config), seed)
    return sampler.sample(n)


@pytest.fixture(scope="module")
def instances(config, calendar, market, directory):
    return sample(config, calendar, market, directory)


def test_every_type_has_a_template_with_known_metric_and_dimensions():
    templates = load_templates()
    assert set(templates) == set(SCENARIO_TYPES)
    for template in templates.values():
        metric = yaml.safe_load((METRICS / f"{template.metric}.yaml").read_text(encoding="utf-8"))
        assert set(template.dimension_path) <= set(metric["dimensions"]), template.type


def test_the_fifty_instances_are_schema_valid_and_spread_over_the_types(instances):
    validator = Draft202012Validator(SCHEMA, format_checker=FormatChecker())
    for instance in instances:
        errors = [e.message for e in validator.iter_errors(instance.model_dump(mode="json"))]
        assert not errors, (instance.id, errors)
    assert len({i.id for i in instances}) == 50
    per_type = defaultdict(int)
    for instance in instances:
        per_type[instance.type] += 1
    assert per_type == dict.fromkeys(SCENARIO_TYPES, 5)


def test_every_expected_metric_exists_and_supports_its_dimension_path(instances):
    for instance in instances:
        path = METRICS / f"{instance.expected.metric}.yaml"
        metric = yaml.safe_load(path.read_text(encoding="utf-8"))
        dimensions = {step.dimension for step in instance.expected.dimension_path}
        assert dimensions <= set(metric["dimensions"]), instance.id


def footprint(instance, config, market, directory):
    """Days, regions and categories an instance changes, derived from its file alone."""
    everywhere = set(np.unique(market.customer_region).tolist())
    every_category = set(range(len(config.categories)))
    scope, kind = instance.scope, instance.type
    lead = int(instance.parameters.get("promotion_days", 0))
    start, end = instance.window.start - timedelta(days=lead), instance.window.end

    def regions_of(customers):
        return set(np.unique(market.customer_region[customers]).tolist())

    if kind in ("stockout", "delivery_delay"):
        regions = regions_of(
            market.customer_warehouse == directory.warehouse_id(scope["warehouse"])
        )
    elif kind == "rep_departure":
        regions = regions_of(market.customer_rep == directory.rep_id(scope["sales_rep"]))
    elif kind == "channel_competitor":
        regions = {directory.city_region[directory.city_id(scope["city"])]}
    elif kind == "mix_shift":
        regions = {directory.region_id(scope["region"])}
    else:
        regions = everywhere
    if kind == "stockout":
        brand = market.product_brand == directory.brand_id(scope["brand"])
        categories = set(np.unique(market.product_category[brand]).tolist())
        if "product" in scope:
            sku = market.product_ids == directory.product_id(scope["product"])
            categories = set(market.product_category[sku].tolist())
    elif "category" in scope:
        categories = {directory.category_id(scope["category"]) - 1}
    else:
        categories = every_category
    return start, end, regions, categories


def test_instances_sharing_days_touch_different_regions_or_categories(
    instances, config, market, directory
):
    footprints = [(i.id, footprint(i, config, market, directory)) for i in instances]
    for index, (a, (start_a, end_a, regions_a, categories_a)) in enumerate(footprints):
        for b, (start_b, end_b, regions_b, categories_b) in footprints[index + 1 :]:
            if start_a < end_b and start_b < end_a:
                assert not (regions_a & regions_b and categories_a & categories_b), (a, b)


def test_windows_fall_in_their_period_and_seasonal_ones_on_the_calendar(
    instances, config, calendar
):
    allowed = period(config)
    for instance in instances:
        window = instance.window
        if instance.type == "pipeline_fault":
            assert allowed.faults_from <= window.start and window.end <= allowed.faults_until
        else:
            assert allowed.start <= window.start and window.end <= allowed.end
        if instance.type == "seasonal_control":
            assert instance.expected.magnitude is None
            if instance.parameters["occasion"] == "ramadan":
                assert calendar.ramadan_day(window.start) == 1
            else:
                days = [
                    window.start + timedelta(days=d)
                    for d in range((window.end - window.start).days)
                ]
                assert all(calendar.is_holiday(day) for day in days)


def test_the_same_seed_gives_the_same_instances_and_ground_truth(
    instances, config, calendar, market, directory, tmp_path
):
    again = sample(config, calendar, market, directory)
    assert [i.model_dump() for i in again] == [i.model_dump() for i in instances]
    first = write_ground_truth(instances, tmp_path / "first")
    second = write_ground_truth(again, tmp_path / "second")
    assert first.name == second.name == run_id(instances)
    files = sorted(p.name for p in first.iterdir())
    assert files == sorted(p.name for p in second.iterdir())
    assert len(files) == 50
    for name in files:
        assert (first / name).read_bytes() == (second / name).read_bytes()


def test_the_ground_truth_files_are_schema_valid(instances, tmp_path):
    folder = write_ground_truth(instances, tmp_path)
    validator = Draft202012Validator(
        {"$ref": "#/$defs/ground_truth"} | {"$defs": SCHEMA["$defs"]},
        format_checker=FormatChecker(),
    )
    for path in folder.iterdir():
        document = json.loads(path.read_text(encoding="utf-8"))
        assert not list(validator.iter_errors(document)), path.name
        assert document["run_id"] == folder.name


def test_another_seed_gives_other_instances(instances, config, calendar, market, directory):
    other = sample(config, calendar, market, directory, seed=8)
    assert run_id(other) != run_id(instances)


# --- Effects ------------------------------------------------------------------------------


@dataclass
class Data:
    orders: dict[str, tuple]  # order id -> order row
    lines: list[tuple]
    deliveries: list[tuple]
    returns: list[tuple]  # returned or still to come
    promotions: list[tuple]
    prices: list[tuple]


def scenario(kind: str, scope: dict[str, str], parameters: dict, window: Window = WINDOW):
    return Instance(
        id=f"{kind}-01",
        type=kind,
        description="test",
        window=window,
        scope=scope,
        parameters=parameters,
        expected=Expected(
            metric="units_sold", cause_type="business", dimension_path=[], magnitude=0
        ),
    )


@pytest.fixture(scope="module")
def generate(config, calendar, market, directory):
    def run(*instances: Instance) -> Data:
        plan = ScenarioPlan(config, market, directory, list(instances)) if instances else None
        prices = plan_prices(config, market, START, END, SEED, plan.price_changes() if plan else ())
        promotions = plan_promotions(
            config, market, START, END, SEED, plan.promotions() if plan else ()
        )
        batches = list(
            generate_history(
                config, calendar, market, START, END, SEED, 1.0, prices, promotions, plan
            )
        )
        return Data(
            orders={o[0]: o for b in batches for o in b.orders},
            lines=[line for b in batches for line in b.lines],
            deliveries=[d for b in batches for d in b.deliveries],
            returns=[r for b in batches for r in b.returns + b.pending_returns],
            promotions=promotions.rows,
            prices=prices.rows,
        )

    return run


@pytest.fixture(scope="module")
def baseline(generate):
    return generate()


@pytest.fixture(scope="module")
def ids(market, directory):
    """Lookups from ERP ids to market attributes."""
    customer = {int(c): i for i, c in enumerate(market.customer_ids)}
    product = {int(p): i for i, p in enumerate(market.product_ids)}
    return customer, product


def placed_in(order: tuple, window: Window = WINDOW) -> bool:
    return window.start.isoformat() <= order[6][:10] < window.end.isoformat()


def orders_where(data: Data, keep) -> int:
    return sum(1 for o in data.orders.values() if placed_in(o) and keep(o))


def units_where(data: Data, keep, window: Window = WINDOW) -> int:
    return sum(
        line[4]
        for line in data.lines
        if placed_in(data.orders[line[0]], window)
        and data.orders[line[0]][5] != "CANCELLED"
        and keep(data.orders[line[0]], line)
    )


@pytest.mark.statistical
def test_a_brand_out_of_stock_sells_nothing_in_its_warehouse(
    generate, baseline, market, directory, ids
):
    _, product = ids
    warehouse = directory.warehouse_id("CAS")
    brand = directory.brand_id("Azura")
    data = generate(scenario("stockout", {"warehouse": "CAS", "brand": "Azura"}, {}))

    def of_brand(order, line):
        return order[3] == warehouse and market.product_brand[product[line[2]]] == brand

    categories = set(market.product_category[market.product_brand == brand].tolist())

    def of_its_categories(order, line):
        return order[3] == warehouse and market.product_category[product[line[2]]] in categories

    assert units_where(baseline, of_brand) > 1000
    assert units_where(data, of_brand) == 0
    # Customers buy other brands instead: the categories hold up.
    ratio = units_where(data, of_its_categories) / units_where(baseline, of_its_categories)
    assert ratio == pytest.approx(1.0, abs=0.06)


@pytest.mark.statistical
def test_a_sku_out_of_stock_sells_nothing_in_its_warehouse(generate, baseline, market, directory):
    warehouse = directory.warehouse_id("CAS")
    brand = directory.brands[int(market.product_brand[0])]  # the brand of product 1
    scope = {"warehouse": "CAS", "brand": brand, "product": directory.products[1]}
    data = generate(scenario("stockout", scope, {}))

    def of_sku(order, line):
        return order[3] == warehouse and line[2] == 1

    assert units_where(baseline, of_sku) > 0
    assert units_where(data, of_sku) == 0


@pytest.mark.statistical
def test_a_rep_departure_lowers_the_orders_of_the_portfolio(generate, baseline, market, directory):
    reps, counts = np.unique(market.customer_rep, return_counts=True)
    rep = int(reps[np.argmax(counts)])
    code = directory.sales_reps[rep]
    data = generate(scenario("rep_departure", {"sales_rep": code}, {"drop": 0.5}))

    def of_portfolio(order):
        return order[2] == rep

    ratio = orders_where(data, of_portfolio) / orders_where(baseline, of_portfolio)
    assert ratio == pytest.approx(0.5, abs=0.1)
    assert orders_where(data, lambda o: o[2] != rep) == pytest.approx(
        orders_where(baseline, lambda o: o[2] != rep), rel=0.05
    )


@pytest.mark.statistical
def test_a_price_increase_raises_prices_and_lowers_units_with_elasticity(
    generate, baseline, market, directory, ids
):
    _, product = ids
    dairy = directory.category_id("Dairy") - 1
    data = generate(
        scenario("price_increase", {"category": "Dairy"}, {"increase": 0.15, "elasticity": 2.0})
    )

    def of_dairy(order, line):
        return market.product_category[product[line[2]]] == dairy

    ratio = units_where(data, of_dairy) / units_where(baseline, of_dairy)
    assert ratio == pytest.approx(1.15**-2.0, abs=0.04)

    def mean_price(d, window):
        prices = [
            float(line[5])
            for line in d.lines
            if placed_in(d.orders[line[0]], window) and of_dairy(None, line)
        ]
        return np.mean(prices)

    after = Window(start=WINDOW.end, end=END)
    assert mean_price(data, WINDOW) / mean_price(baseline, WINDOW) == pytest.approx(1.15, abs=0.01)
    assert mean_price(data, after) / mean_price(baseline, after) == pytest.approx(1.0, abs=0.01)
    dairy_ids = {int(p) for p in market.product_ids[market.product_category == dairy]}
    changes = defaultdict(set)
    for _, product_id, effective_from, _ in data.prices:
        changes[effective_from].add(product_id)
    assert dairy_ids <= changes[WINDOW.start.isoformat()]
    assert dairy_ids <= changes[WINDOW.end.isoformat()]


@pytest.mark.statistical
def test_sales_fall_back_when_a_promotion_ends(generate, baseline, config, market, directory, ids):
    _, product = ids
    brand = directory.brand_id("Tala Care")
    category = directory.category_id("Personal care") - 1
    days = 12
    data = generate(
        scenario(
            "promo_end",
            {"brand": "Tala Care", "category": "Personal care"},
            {"discount_pct": 20, "promotion_days": days},
        )
    )
    promoted = market.product_brand == brand
    promoted_ids = {
        int(p) for p in market.product_ids[promoted & (market.product_category == category)]
    }
    rows = [r for r in data.promotions if r not in baseline.promotions]
    assert {r[1] for r in rows} == promoted_ids
    assert {(r[3], r[4], r[5]) for r in rows} == {("2026-04-01", "2026-04-12", "20.00")}

    def share(d, window):
        def of_category(order, line):
            return market.product_category[product[line[2]]] == category

        def of_brand(order, line):
            return of_category(order, line) and line[2] in promoted_ids

        return units_where(d, of_brand, window) / units_where(d, of_category, window)

    promotion = Window(start=START, end=WINDOW.start)
    measured = (share(data, WINDOW) / share(data, promotion)) / (
        share(baseline, WINDOW) / share(baseline, promotion)
    )
    s = market.popularity[promoted & (market.product_category == category)].sum()
    uplift = config.demand.promotion_uplift
    expected = s / (uplift * s / (uplift * s + 1 - s))
    assert measured == pytest.approx(expected, abs=0.06)


@pytest.mark.statistical
def test_a_delivery_delay_makes_a_warehouse_late_and_lifts_cancellations(generate, directory):
    warehouse = directory.warehouse_id("FEZ")
    data = generate(
        scenario(
            "delivery_delay",
            {"warehouse": "FEZ"},
            {"late_share": 0.6, "extra_days": 2, "cancellation_rate": 0.12},
        )
    )
    window_orders = {o[0] for o in data.orders.values() if placed_in(o) and o[3] == warehouse}
    delivered = [d for d in data.deliveries if d[0] in window_orders and d[5] is not None]
    on_time = np.mean([d[5][:10] <= d[2] for d in delivered])
    assert on_time == pytest.approx(0.4, abs=0.04)
    lateness = [
        (date.fromisoformat(d[5][:10]) - date.fromisoformat(d[2])).days
        for d in delivered
        if d[5][:10] > d[2]
    ]
    assert min(lateness) >= 3  # one or two late days, plus two extra
    cancelled = np.mean([data.orders[o][5] == "CANCELLED" for o in window_orders])
    assert cancelled == pytest.approx(0.12, abs=0.03)
    others = [d for d in data.deliveries if d[1] != warehouse and d[5] is not None]
    assert np.mean([d[5][:10] <= d[2] for d in others]) > 0.88


@pytest.mark.statistical
def test_an_online_competitor_lowers_ecommerce_orders_of_its_city(
    generate, baseline, market, directory, ids
):
    customer, _ = ids
    city = directory.city_id("Casablanca")
    data = generate(scenario("channel_competitor", {"city": "Casablanca"}, {"drop": 0.5}))

    def ecommerce_in_city(order):
        index = customer[order[1]]
        return order[4] == "ECOMMERCE" and market.customer_city[index] == city

    ratio = orders_where(data, ecommerce_in_city) / orders_where(baseline, ecommerce_in_city)
    assert ratio == pytest.approx(0.5, abs=0.1)

    # Everything else holds: other cities and channels (a large population, so a tight bound).
    def elsewhere(order):
        return market.customer_city[customer[order[1]]] != city

    ratio = orders_where(data, elsewhere) / orders_where(baseline, elsewhere)
    assert ratio == pytest.approx(1.0, abs=0.03)


@pytest.mark.statistical
def test_a_returns_spike_multiplies_the_returns_of_a_brand(generate, market, directory, ids):
    _, product = ids
    brand = directory.brand_id("Saharo")
    category = directory.category_id("Canned food") - 1
    data = generate(
        scenario("returns_spike", {"brand": "Saharo", "category": "Canned food"}, {"factor": 5.0})
    )

    def return_share(keep):
        lines = [
            line
            for line in data.lines
            if placed_in(data.orders[line[0]])
            and data.orders[line[0]][9] is not None
            and keep(product[line[2]])
        ]
        returned = {(r[0], r[1]) for r in data.returns}
        return np.mean([(line[0], line[2]) in returned for line in lines])

    def spiked(index):
        return market.product_brand[index] == brand and market.product_category[index] == category

    rate = 0.015
    assert return_share(spiked) == pytest.approx(5 * rate, abs=0.02)
    assert return_share(lambda index: not spiked(index)) == pytest.approx(rate, abs=0.005)


@pytest.mark.statistical
def test_a_mix_shift_moves_orders_between_channels_of_a_region(
    generate, baseline, market, directory, ids
):
    customer, _ = ids
    region = directory.region_id("CSE")
    data = generate(
        scenario(
            "mix_shift",
            {"region": "CSE", "from_channel": "TRADITIONAL", "to_channel": "MODERN_TRADE"},
            {"shift": 0.3},
        )
    )

    def in_region(channel=None):
        def keep(order):
            index = customer[order[1]]
            in_it = market.customer_region[index] == region
            return in_it and (channel is None or order[4] == channel)

        return keep

    losing = orders_where(data, in_region("TRADITIONAL")) / orders_where(
        baseline, in_region("TRADITIONAL")
    )
    assert losing == pytest.approx(0.7, abs=0.06)
    gaining = orders_where(data, in_region("MODERN_TRADE")) / orders_where(
        baseline, in_region("MODERN_TRADE")
    )
    assert gaining > 1.3
    total = orders_where(data, in_region()) / orders_where(baseline, in_region())
    assert total == pytest.approx(1.0, abs=0.05)


@pytest.mark.statistical
def test_seasonal_controls_and_pipeline_faults_leave_the_generated_data_alone(generate, baseline):
    data = generate(
        scenario("seasonal_control", {}, {"occasion": "throne_day"}),
        scenario("pipeline_fault", {"table": "orders"}, {"mode": "pause"}),
    )
    assert data.orders == baseline.orders
    assert data.lines == baseline.lines
    assert data.prices == baseline.prices
    assert data.promotions == baseline.promotions


@pytest.mark.statistical
def test_a_scenario_leaves_the_days_outside_its_window_untouched(generate, baseline):
    data = generate(scenario("stockout", {"warehouse": "CAS", "brand": "Azura"}, {}))
    assert data.lines != baseline.lines

    def outside(d):
        return [line for line in d.lines if not placed_in(d.orders[line[0]])]

    assert outside(data) == outside(baseline)


def test_a_stockout_may_not_empty_a_whole_category(config, market, directory):
    water = market.product_category == directory.category_id("Water") - 1
    rifia = directory.brand_id("Rifia")
    only_rifia = replace(market, product_brand=np.where(water, rifia, market.product_brand))
    instance = scenario("stockout", {"warehouse": "CAS", "brand": "Rifia"}, {})
    with pytest.raises(ValueError, match="whole category"):
        resolve(instance, config, only_rifia, directory)


def test_instance_files_round_trip(instances, tmp_path):
    save_instances(instances, tmp_path)
    assert sorted(load_instances(tmp_path), key=lambda i: i.id) == sorted(
        instances, key=lambda i: i.id
    )
