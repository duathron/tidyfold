# AGENTS.md

Repository guide for coding agents working on tidyfold.

- Python >= 3.12, stdlib only at runtime.
- Work test-first; run `uv run ruff format --check . && uv run ruff check . && uv run pytest`.
- Never push directly to `main`; every change goes through a pull request.
- Find the tier of a change with `python3 scripts/tier.py origin/main`.
- Process details: see CONTRIBUTING.md.
