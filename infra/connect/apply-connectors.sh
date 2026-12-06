#!/usr/bin/env bash
# Creates or updates every connector of infra/connect/connectors/, idempotently.
#
# PUT /connectors/<name>/config creates the connector when it does not exist and replaces
# its configuration otherwise, so running this script twice changes nothing.
# The connector name is the file name without .json.
#
# Usage: apply-connectors.sh <connect-url> <connectors-dir>
set -euo pipefail

connect_url="${1:-http://localhost:8083}"
connectors_dir="${2:-infra/connect/connectors}"

for attempt in $(seq 1 60); do
  if curl -fsS "$connect_url/connectors" > /dev/null 2>&1; then
    break
  fi
  if [ "$attempt" -eq 60 ]; then
    echo "Kafka Connect is not reachable at $connect_url" >&2
    exit 1
  fi
  sleep 2
done

for file in "$connectors_dir"/*.json; do
  name="$(basename "$file" .json)"
  response=$(mktemp)
  status=$(curl -sS -o "$response" -w '%{http_code}' -X PUT \
    -H 'Content-Type: application/json' --data @"$file" \
    "$connect_url/connectors/$name/config")
  if [ "$status" != "200" ] && [ "$status" != "201" ]; then
    echo "connector $name: HTTP $status" >&2
    cat "$response" >&2
    exit 1
  fi
  echo "connector $name applied (HTTP $status)"
done
