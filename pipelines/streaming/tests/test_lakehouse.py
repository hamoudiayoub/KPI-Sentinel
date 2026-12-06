"""The lakehouse foundation: Spark and Trino share Iceberg tables through Nessie and MinIO.

Needs the lake profile (`make up PROFILE=lake`); the Spark image is built on first use.
Run it with `uv run python pipelines/streaming/tests/smoke_spark_trino.py` or
`make test-integration`. Every table it creates is in a schema of its own or has a unique
name, and is dropped at the end together with its files: with Nessie, DROP TABLE only
removes the catalog entry, since older commits may still point to the files.
"""

import json
import re
import urllib.request
import uuid
from collections.abc import Iterator
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

import boto3
import pytest
import trino
from botocore.config import Config
from stack_helpers import read_env_file, run_compose
from trino.exceptions import TrinoUserError

pytestmark = pytest.mark.integration

LAYERS = {"bronze", "silver", "staging", "intermediate", "gold", "quality"}
ADMIN = "sentinel"
AGENT = "agent_ro"
SPARK_JOB = "/opt/sentinel/streaming/tests/spark_roundtrip.py"

# Written by Trino, read by Spark; and the reverse (the rows of spark_roundtrip.py).
TRINO_ROWS = [
    (1, "Rabat", Decimal("3.10"), date(2026, 11, 1)),
    (2, "Fes", Decimal("99.99"), date(2026, 11, 2)),
]
SPARK_ROWS = [
    (1, "Casablanca", Decimal("12.50"), date(2026, 11, 2)),
    (2, "Tangier", Decimal("7.25"), date(2026, 11, 3)),
]


@pytest.fixture(scope="module")
def env() -> dict[str, str]:
    return read_env_file()


def query(env: dict[str, str], sql: str, user: str = ADMIN) -> list[list]:
    """Runs one statement on Trino as `user` and returns every row."""
    connection = trino.dbapi.connect(
        host="localhost", port=int(env.get("TRINO_PORT", "8088")), user=user, catalog="lakehouse"
    )
    with closing(connection):
        cursor = connection.cursor()
        cursor.execute(sql)
        return cursor.fetchall()


@pytest.fixture(scope="module")
def s3(env: dict[str, str]):
    """S3 client on MinIO with the lakehouse service account, the one Spark and Trino use."""
    return boto3.client(
        "s3",
        endpoint_url=f"http://localhost:{env.get('MINIO_API_PORT', '9000')}",
        aws_access_key_id=env["LAKEHOUSE_S3_ACCESS_KEY"],
        aws_secret_access_key=env["LAKEHOUSE_S3_SECRET_KEY"],
        region_name="us-east-1",
        config=Config(s3={"addressing_style": "path"}),
    )


def drop_table(env: dict[str, str], s3, table: str) -> None:
    """Drops a table created by the test, then deletes its files from MinIO."""
    try:
        ddl = query(env, f"SHOW CREATE TABLE {table}")[0][0]
    except TrinoUserError:
        return  # never created
    location = re.search(r"location = '(s3://[^']+)'", ddl).group(1)
    query(env, f"DROP TABLE {table}")
    bucket, prefix = location.removeprefix("s3://").split("/", 1)
    pages = s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=f"{prefix}/")
    for page in pages:
        keys = [{"Key": item["Key"]} for item in page.get("Contents", [])]
        if keys:
            s3.delete_objects(Bucket=bucket, Delete={"Objects": keys})


def spark_submit(*args: str) -> str:
    """Runs a PySpark job in the Spark image and returns its standard output."""
    built = run_compose("--profile", "tools", "build", "spark", timeout_s=1800)
    if built.returncode != 0:
        raise RuntimeError(built.stderr[-3000:])
    result = run_compose(
        "--profile", "tools", "run", "--rm", "spark", "/opt/spark/bin/spark-submit", *args,
        timeout_s=900,
    )  # fmt: skip
    if result.returncode != 0:
        raise RuntimeError(result.stderr[-3000:])
    return result.stdout


def marked(output: str, marker: str) -> str:
    """The rest of the line that starts with `marker` in the job output."""
    for line in output.splitlines():
        if line.startswith(f"{marker} "):
            return line.removeprefix(f"{marker} ")
    raise AssertionError(f"no {marker} line in the Spark output:\n{output[-3000:]}")


@dataclass(frozen=True)
class Roundtrip:
    schema: str
    spark_reference: str
    spark_read: list[dict]


@pytest.fixture(scope="module")
def roundtrip(env: dict[str, str], s3) -> Iterator[Roundtrip]:
    """Trino writes a table, then one Spark job reads it and writes another."""
    schema = f"smoke_{uuid.uuid4().hex[:8]}"
    query(env, f"CREATE SCHEMA lakehouse.{schema}")
    try:
        values = ", ".join(f"({i}, '{c}', DECIMAL '{a}', DATE '{d}')" for i, c, a, d in TRINO_ROWS)
        query(
            env,
            f"CREATE TABLE lakehouse.{schema}.from_trino AS "
            f"SELECT * FROM (VALUES {values}) AS t(id, city, amount, sold_on)",
        )
        output = spark_submit(SPARK_JOB, schema)
        yield Roundtrip(
            schema=schema,
            spark_reference=marked(output, "SMOKE-REFERENCE"),
            spark_read=json.loads(marked(output, "SMOKE-ROWS")),
        )
    finally:
        for table in ("from_trino", "from_spark"):
            drop_table(env, s3, f"lakehouse.{schema}.{table}")
        query(env, f"DROP SCHEMA IF EXISTS lakehouse.{schema}")


def test_trino_has_one_schema_per_layer(env):
    schemas = {row[0] for row in query(env, "SHOW SCHEMAS FROM lakehouse")}
    assert schemas >= LAYERS


def test_spark_reads_the_table_trino_wrote(roundtrip):
    expected = [
        {"id": i, "city": c, "amount": str(a), "sold_on": d.isoformat()}
        for i, c, a, d in TRINO_ROWS
    ]
    assert roundtrip.spark_read == expected


def test_trino_reads_the_table_spark_wrote(env, roundtrip):
    rows = query(env, f"SELECT * FROM lakehouse.{roundtrip.schema}.from_spark ORDER BY id")
    assert [tuple(row) for row in rows] == SPARK_ROWS


def test_spark_loads_the_nessie_sql_extensions(roundtrip):
    assert roundtrip.spark_reference == "main"


def test_the_data_files_of_both_engines_are_in_minio(env, s3, roundtrip):
    for table in ("from_trino", "from_spark"):
        files = query(env, f'SELECT file_path FROM lakehouse.{roundtrip.schema}."{table}$files"')
        assert files, f"{table} has no data file"
        for (path,) in files:
            bucket, key = path.removeprefix("s3://").split("/", 1)
            assert (bucket, key.endswith(".parquet")) == ("lakehouse", True)
            assert s3.head_object(Bucket=bucket, Key=key)["ContentLength"] > 0


def test_the_nessie_log_shows_the_commits_of_both_engines(env, roundtrip):
    url = (
        f"http://localhost:{env.get('NESSIE_PORT', '19120')}"
        "/api/v2/trees/main/history?fetch=ALL&max-records=200"
    )
    with urllib.request.urlopen(url, timeout=10) as response:
        log = json.load(response)
    touched = {
        tuple(operation["key"]["elements"])
        for entry in log["logEntries"]
        for operation in entry.get("operations") or []
    }
    assert (roundtrip.schema, "from_trino") in touched
    assert (roundtrip.schema, "from_spark") in touched


@pytest.fixture(scope="module")
def access_tables(env: dict[str, str], s3) -> Iterator[dict[str, str]]:
    """One small table in gold, silver and quality, plus quality.dq_results if missing."""
    suffix = uuid.uuid4().hex[:8]
    tables = {layer: f"lakehouse.{layer}.smoke_access_{suffix}" for layer in ("gold", "silver")}
    tables["quality"] = f"lakehouse.quality.smoke_access_{suffix}"
    tables["dq_results"] = "lakehouse.quality.dq_results"
    missing = not query(env, "SHOW TABLES FROM lakehouse.quality LIKE 'dq_results'")
    created = [name for key, name in tables.items() if key != "dq_results" or missing]
    for name in created:
        query(env, f"CREATE TABLE {name} AS SELECT 1 AS id")
    try:
        yield {**tables, "suffix": suffix}
    finally:
        for name in created:
            drop_table(env, s3, name)


def test_the_agent_reads_gold_and_the_quality_results(env, access_tables):
    assert query(env, f"SELECT id FROM {access_tables['gold']}", user=AGENT) == [[1]]
    assert query(env, f"SELECT count(*) FROM {access_tables['dq_results']}", user=AGENT)


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT id FROM {silver}",
        "SELECT id FROM {quality}",
        "INSERT INTO {gold} VALUES 2",
        "DELETE FROM {gold}",
        "DROP TABLE {gold}",
        "CREATE TABLE lakehouse.gold.smoke_agent_{suffix} AS SELECT 1 AS id",
        "CREATE SCHEMA lakehouse.smoke_agent_{suffix}",
    ],
)
def test_the_agent_can_neither_write_nor_read_outside_gold(env, access_tables, statement):
    with pytest.raises(TrinoUserError, match="Access Denied"):
        query(env, statement.format(**access_tables), user=AGENT)


def test_the_agent_cannot_switch_to_another_user(env, access_tables):
    connection = trino.dbapi.connect(
        host="localhost", port=int(env.get("TRINO_PORT", "8088")), user=AGENT, catalog="lakehouse"
    )
    with closing(connection), pytest.raises(TrinoUserError, match="Access Denied"):
        cursor = connection.cursor()
        cursor.execute(f"SET SESSION AUTHORIZATION {ADMIN}")
        cursor.fetchall()
        cursor.execute(f"SELECT id FROM {access_tables['silver']}")
        cursor.fetchall()
