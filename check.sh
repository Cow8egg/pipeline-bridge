#!/bin/sh
# Usage: sh check.sh from the repository root with QA dependencies installed.
set -eu
export MYPY_CACHE_DIR=/dev/null
python3 -m compileall -q bridge tests
black --check bridge tests
flake8 bridge tests
ruff check bridge tests
mypy bridge
python3 -m unittest -v tests.test_recovery tests.test_transport
output=$(mktemp)
trap 'rm -f "$output"' EXIT
python3 -m bridge demo > "$output"
diff -u evidence/replay.txt "$output"
python3 -m bridge demo --json > "$output"
diff -u evidence/report.json "$output"
