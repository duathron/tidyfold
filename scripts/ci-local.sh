#!/bin/sh
# The single check list; CI and the Linux container both run this.
set -eu
uv sync --frozen
uv run python -V
uv run ruff format --check .
uv run ruff check .
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
uv run pytest --collect-only -q --color=no > "$T/collect.txt"
uv run pytest --junitxml="$T/junit.xml" -rs
uv run python scripts/count_tests.py "$T/collect.txt" "$T/junit.xml"
