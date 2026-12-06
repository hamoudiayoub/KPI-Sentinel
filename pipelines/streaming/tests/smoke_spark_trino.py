"""Smoke test of the lakehouse foundation, as one command.

    uv run python pipelines/streaming/tests/smoke_spark_trino.py

Runs the checks of test_lakehouse.py against the running lake profile: Spark and Trino
read each other's tables, the data files are in MinIO, Nessie logs the commits, and the
agent's read-only Trino user stays inside gold and quality.dq_results.
"""

import sys
from pathlib import Path

import pytest

if __name__ == "__main__":
    tests = Path(__file__).with_name("test_lakehouse.py")
    sys.exit(pytest.main([str(tests), "-v", "-m", "integration"]))
