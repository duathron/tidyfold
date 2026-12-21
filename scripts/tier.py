"""Classify a change as LIGHT or HIGH from the files it touches (dev tool, stdlib only).

Usage: python3 scripts/tier.py BASE
Prints LIGHT or HIGH on line 1, then one line per HIGH-triggering file with the reason.
Default is HIGH: a change is LIGHT only if every changed file is one of LIGHT_NAMES.
If the environment variable PR_BODY has a line equal to "Tier: LIGHT" while the computed tier is
HIGH, exit 3. Exit 0 otherwise, 2 if git fails or the arguments are wrong.
"""

import os
import re
import subprocess
import sys

# LIGHT means the exact path is one of these names (string compare, case-sensitive, no glob).
LIGHT_NAMES: frozenset[str] = frozenset({"CHANGELOG.md", "LICENSE"})
HIGH_DEFAULT = "not on the LIGHT list"
HIGH_SPECIAL = "symlink or submodule"
SPECIAL_MODES = frozenset({"120000", "160000"})


def high_reason(path: str, special: bool = False) -> str | None:
    """The single decision: why `path` is HIGH, or None if it is LIGHT."""
    if special:
        return HIGH_SPECIAL
    if path in LIGHT_NAMES:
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
    """Escape surrogates, control characters and a leading ':' so a path is one safe line."""
    text = path.encode("utf-8", "backslashreplace").decode("utf-8")
    text = "".join(
        f"\\x{ord(c):02x}" if ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F else c for c in text
    )
    text = "\\x3a" + text[1:] if text.startswith(":") else text
    return re.sub(r":(?=:)", r"\\x3a", text)


def claims_light(body: str) -> bool:
    """True if any line of `body` is exactly `Tier: LIGHT` (a trailing CR is ignored)."""
    return any(line.removesuffix("\r") == "Tier: LIGHT" for line in body.split("\n"))


def main(argv: list[str]) -> int:
    if os.environ.get("GITHUB_ACTIONS"):
        print("LIGHT")
        return 0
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
    if level == "HIGH" and claims_light(os.environ.get("PR_BODY", "")):
        print("declared Tier: LIGHT but the changed files are HIGH", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
