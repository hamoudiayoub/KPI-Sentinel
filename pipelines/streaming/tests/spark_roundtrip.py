"""Spark side of the lakehouse smoke test, run inside the Spark container.

Reads the table Trino wrote, writes a table for Trino to read, and prints what it saw on
lines starting with a marker, which the test on the host parses (Spark logs go to stderr).

Usage: spark-submit spark_roundtrip.py <schema>
"""

import json
import sys

from pyspark.sql import SparkSession

SPARK_ROWS = [(1, "Casablanca", "12.50", "2026-11-02"), (2, "Tangier", "7.25", "2026-11-03")]


def main(schema: str) -> None:
    spark = SparkSession.builder.appName("lakehouse-smoke").getOrCreate()

    # The Nessie SQL extensions are loaded: this statement only exists through them.
    reference = spark.sql("SHOW REFERENCE IN lakehouse").collect()[0]["name"]
    print(f"SMOKE-REFERENCE {reference}")

    read = spark.table(f"lakehouse.{schema}.from_trino").orderBy("id").collect()
    print("SMOKE-ROWS " + json.dumps([row.asDict() for row in read], default=str))

    spark.createDataFrame(
        SPARK_ROWS, "id INT, city STRING, amount STRING, sold_on STRING"
    ).selectExpr(
        "id", "city", "CAST(amount AS DECIMAL(12, 2)) AS amount", "CAST(sold_on AS DATE) AS sold_on"
    ).writeTo(f"lakehouse.{schema}.from_spark").create()

    spark.stop()


if __name__ == "__main__":
    main(sys.argv[1])
