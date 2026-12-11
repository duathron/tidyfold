# AGENTS.md

Repository guide for coding agents working on tidyfold.

- Python >= 3.12, stdlib only at runtime.
- Work test-first; run `uv run ruff format --check . && uv run ruff check . && uv run pytest`.
- Never push directly to `main`; every change goes through a pull request.
- The `tier` check computes the tier of a change with `main`'s `scripts/tier.py`. Put the line `Tier: HIGH` or `Tier: LIGHT` in the PR text; the check fails if you write `Tier: LIGHT` and the changed files are HIGH.
- Process details: see CONTRIBUTING.md.
