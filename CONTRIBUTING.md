# Contributing

- Work on a branch and open a pull request. No direct pushes to `main`.
- The 5 required checks (`tier` and the `checks` matrix: macOS and Ubuntu, Python 3.12 and 3.14) must be green.
- Merging: the owner merges every PR by button. Claude never merges a PR.
- The `tier` check computes the tier of your change with `main`'s `scripts/tier.py`. Put the line `Tier: HIGH` or `Tier: LIGHT` in the PR text; the check fails if you write `Tier: LIGHT` and the changed files are HIGH. Only `CHANGELOG.md` and `LICENSE` are LIGHT.
- LIGHT: CI green plus one independent review (at most 3 rounds, then ask).
- HIGH: the full process: a gated plan, security and adversarial review, and a mutation run on the changed lines at the end of the part.
- Run `uvx pre-commit install` once per clone (format and lint run before each commit).
