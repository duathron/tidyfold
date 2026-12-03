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
# Checked first, against the lowercased path (fail-safe on case-insensitive file systems):
# these never count as LIGHT even if a LIGHT rule would match. Patterns are lowercase.
HIGH_OVERRIDES: tuple[tuple[str, str], ...] = (
    ("skills/*", "skills/ steers Bash in the plugin"),
    (".claude-plugin/*", ".claude-plugin/ steers the plugin"),
    ("claude.md", "agent instructions"),
    ("agents.md", "agent instructions"),
    ("contributing.md", "process rules"),
    ("*/claude.md", "agent instructions"),
    ("*/agents.md", "agent instructions"),
)
HIGH_DEFAULT = "not on the LIGHT list"
HIGH_SPECIAL = "symlink or submodule"
SPECIAL_MODES = frozenset({"120000", "160000"})


def high_reason(path: str, special: bool = False) -> str | None:
    """The single decision: why `path` is HIGH, or None if it is LIGHT."""
    if special:
        return HIGH_SPECIAL
    lowered = path.lower()
    for pattern, reason in HIGH_OVERRIDES:
        if fnmatchcase(lowered, pattern):
            return reason
    if any(fnmatchcase(path, pattern) for pattern, _ in LIGHT_RULES):
        return None
    return HIGH_DEFAULT


def classify(
    paths: list[str], special: frozenset[str] = frozenset()
) -> tuple[str, list[tuple[str, str]]]:
    """Return ("LIGHT" | "HIGH", [(path, reason), ...]) listing only HIGH-triggering paths.

    `special` holds paths whose mode is a symlink or submodule on either side of the diff.
    """
    high = [(p, why) for p in paths if (why := high_reason(p, p in special)) is not None]
    return ("HIGH" if high else "LIGHT"), high


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
        timeout=60,
    ).stdout


def resolve_base(base: str) -> str:
    """Resolve BASE to a commit sha; refuses option-like input."""
    if base.startswith("-"):
        raise ValueError(f"BASE must not start with '-': {base!r}")
    return _git("rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").strip()


def changed(base: str) -> tuple[list[str], frozenset[str]]:
    """Changed paths (old and new side, no rename detection) and the symlink/submodule ones."""
    sha = resolve_base(base)
    tokens = _git("diff", "--raw", "-z", "--no-renames", f"{sha}...HEAD").split("\0")
    paths: list[str] = []
    special: set[str] = set()
    for meta, path in zip(tokens[0::2], tokens[1::2], strict=False):
        modes = meta.lstrip(":").split(" ")[:2]
        paths.append(path)
        if SPECIAL_MODES.intersection(modes):
            special.add(path)
    return paths, frozenset(special)


def _printable(path: str) -> str:
    """Escape undecodable bytes (surrogates) so printing cannot raise."""
    return path.encode("utf-8", "backslashreplace").decode("utf-8")


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: tier.py BASE", file=sys.stderr)
        return 2
    try:
        paths, special = changed(argv[0])
    except (subprocess.SubprocessError, OSError, ValueError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        print(f"tier.py: git failed: {detail}".rstrip(), file=sys.stderr)
        return 2
    level, high = classify(paths, special)
    print(level)
    for path, reason in high:
        print(f"{_printable(path)}  ({reason})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
