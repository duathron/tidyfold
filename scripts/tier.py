"""Classify a change as LIGHT or HIGH from the files it touches (dev tool, stdlib only).

Usage: python3 scripts/tier.py BASE
Prints LIGHT or HIGH on line 1, then one line per HIGH-triggering file with the reason.
Default is HIGH: a change is LIGHT only if every changed file matches LIGHT_RULES.
Exit 0 on success, 2 if git fails.
"""

import subprocess
import sys
from fnmatch import fnmatchcase

# LIGHT list: (glob, why it is safe); fnmatch `*` also crosses `/`. No match means HIGH.
LIGHT_RULES: tuple[tuple[str, str], ...] = (
    ("*.md", "markdown outside skills/"),
    ("tests/*", "tests"),
    ("src/tidyfold/view.py", "view"),
    ("src/tidyfold/__main__.py", "entry shim"),
    ("LICENSE", "license"),
    (".github/PULL_REQUEST_TEMPLATE.md", "PR template"),
)
# Checked first: these never count as LIGHT even if a LIGHT rule would match.
HIGH_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("skills/*", "skills/ steers Bash in the plugin"),
    (".claude-plugin/*", ".claude-plugin/ steers the plugin"),
)
HIGH_DEFAULT = "not on the LIGHT list"


def high_reason(path: str) -> str | None:
    """The single decision: why `path` is HIGH, or None if it is LIGHT."""
    for pattern, reason in HIGH_OVERRIDES:
        if fnmatchcase(path, pattern):
            return reason
    if any(fnmatchcase(path, pattern) for pattern, _ in LIGHT_RULES):
        return None
    return HIGH_DEFAULT


def classify(paths: list[str]) -> tuple[str, list[tuple[str, str]]]:
    """Return ("LIGHT" | "HIGH", [(path, reason), ...]) listing only HIGH-triggering paths."""
    high = [(p, why) for p in paths if (why := high_reason(p)) is not None]
    return ("HIGH" if high else "LIGHT"), high


def changed_paths(base: str) -> list[str]:
    out = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "-z", f"{base}...HEAD"],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout
    return [name for name in out.split("\0") if name]


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: tier.py BASE", file=sys.stderr)
        return 2
    try:
        paths = changed_paths(argv[0])
    except (subprocess.SubprocessError, OSError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        print(f"tier.py: git failed: {detail}".rstrip(), file=sys.stderr)
        return 2
    level, high = classify(paths)
    print(level)
    for path, reason in high:
        print(f"{path}  ({reason})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
