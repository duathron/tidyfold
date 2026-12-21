#!/bin/sh
# The single check list; CI and the Linux container both run this.
set -eu
uv sync --frozen
uv run python -V
uv run ruff format --check .
uv run ruff check .
uv run pytest -rs
