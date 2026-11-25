"""Location decisions: inside-checks, plugin cache, data directory."""

import os
from pathlib import Path


def is_within(inner: Path, outer: Path) -> bool:
    """True if inner is outer or below it, decided by (st_dev, st_ino) chain.

    Raises OSError for missing or dangling paths (fail closed).
    """
    r = os.path.realpath(inner, strict=True)
    o = os.path.realpath(outer, strict=True)
    st = os.stat(o)
    target = (st.st_dev, st.st_ino)
    cur = r
    while True:
        s = os.stat(cur)
        if (s.st_dev, s.st_ino) == target:
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def existing_parent(p: Path) -> Path:
    """Nearest existing ancestor of a normalized absolute path (or p itself)."""
    if not p.is_absolute() or os.path.normpath(p) != str(p) or ".." in p.parts:
        raise ValueError(f"not a normalized absolute path: {p}")
    cur = p
    while not os.path.lexists(cur):
        cur = cur.parent
    return cur
