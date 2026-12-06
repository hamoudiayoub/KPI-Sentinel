"""Natural keys of the ERP reference data, to name scopes the way the business does.

Scenario instances name their scope with codes and names (region code, city name, warehouse
code, sales rep code, brand name, category name, SKU), never with database ids, so an
instance stays readable and the ground truth uses the labels an analyst would see.
"""

from __future__ import annotations

from dataclasses import dataclass

import psycopg

from sentinel_gen.reference import COLUMNS, ReferenceData


@dataclass(frozen=True)
class Directory:
    regions: dict[int, str]  # id -> code
    cities: dict[int, str]  # id -> name
    city_region: dict[int, int]  # city id -> region id
    warehouses: dict[int, str]  # id -> code
    sales_reps: dict[int, str]  # id -> code
    rep_warehouse: dict[int, int]  # sales rep id -> warehouse id
    brands: dict[int, str]  # id -> name
    categories: dict[int, str]  # id -> name
    products: dict[int, str]  # id -> SKU

    @staticmethod
    def _lookup(labels: dict[int, str], label: str, kind: str) -> int:
        for key, value in labels.items():
            if value == label:
                return key
        raise KeyError(f"unknown {kind} {label!r}")

    def region_id(self, code: str) -> int:
        return self._lookup(self.regions, code, "region")

    def city_id(self, name: str) -> int:
        return self._lookup(self.cities, name, "city")

    def warehouse_id(self, code: str) -> int:
        return self._lookup(self.warehouses, code, "warehouse")

    def rep_id(self, code: str) -> int:
        return self._lookup(self.sales_reps, code, "sales rep")

    def brand_id(self, name: str) -> int:
        return self._lookup(self.brands, name, "brand")

    def category_id(self, name: str) -> int:
        return self._lookup(self.categories, name, "category")

    def product_id(self, sku: str) -> int:
        return self._lookup(self.products, sku, "product")


def directory_from_reference(data: ReferenceData) -> Directory:
    """The directory of generated reference data, without a database."""

    def rows(table: str, *names: str) -> list[tuple]:
        indexes = [COLUMNS[table].index(n) for n in names]
        return [tuple(row[i] for i in indexes) for row in data.tables[table]]

    return _build(
        rows("regions", "id", "code"),
        rows("cities", "id", "name", "region_id"),
        rows("warehouses", "id", "code"),
        rows("sales_reps", "id", "code", "warehouse_id"),
        rows("brands", "id", "name"),
        rows("categories", "id", "name"),
        rows("products", "id", "sku"),
    )


def load_directory(conn: psycopg.Connection) -> Directory:
    def rows(sql: str) -> list[tuple]:
        return conn.execute(sql).fetchall()

    return _build(
        rows("SELECT id, code FROM erp.regions"),
        rows("SELECT id, name, region_id FROM erp.cities"),
        rows("SELECT id, code FROM erp.warehouses"),
        rows("SELECT id, code, warehouse_id FROM erp.sales_reps"),
        rows("SELECT id, name FROM erp.brands"),
        rows("SELECT id, name FROM erp.categories"),
        rows("SELECT id, sku FROM erp.products"),
    )


def _build(
    regions: list[tuple],
    cities: list[tuple],
    warehouses: list[tuple],
    reps: list[tuple],
    brands: list[tuple],
    categories: list[tuple],
    products: list[tuple],
) -> Directory:
    return Directory(
        regions=dict(sorted(regions)),
        cities={c[0]: c[1] for c in sorted(cities)},
        city_region={c[0]: c[2] for c in cities},
        warehouses=dict(sorted(warehouses)),
        sales_reps={r[0]: r[1] for r in sorted(reps)},
        rep_warehouse={r[0]: r[2] for r in reps},
        brands=dict(sorted(brands)),
        categories=dict(sorted(categories)),
        products=dict(sorted(products)),
    )
