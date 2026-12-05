# Contributing

- Work on a branch and open a pull request. No direct pushes to `main`.
- The 4 required checks (the `checks` matrix: macOS and Ubuntu, Python 3.12 and 3.14) must be green.
- Merging: a LIGHT PR gets auto-merge (`gh pr merge --auto`) after its review passed (a process rule; GitHub does not enforce the review), and GitHub merges it once the checks are green. A HIGH PR is merged by the owner by button. Claude never merges a PR itself.
- Find the tier of your change with `python3 scripts/tier.py origin/main` and paste the output into the PR.
- LIGHT: CI green plus one independent review (at most 3 rounds, then ask).
- HIGH: the full process: a gated plan, security and adversarial review, and a mutation run on the changed lines at the end of the part.
- Run `uvx pre-commit install` once per clone (format and lint run before each commit).
