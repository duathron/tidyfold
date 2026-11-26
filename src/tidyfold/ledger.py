"""Append-only JSON-lines ledger in the data directory (D14)."""

import hashlib
from pathlib import Path

from tidyfold import config


def code_hash(pkg_dir: Path | None = None) -> str:
    base = pkg_dir if pkg_dir is not None else Path(__file__).parent
    files = sorted(
        (p.relative_to(base).as_posix(), p)
        for p in base.rglob("*.py")
        if "__pycache__" not in p.relative_to(base).parts
    )
    h = hashlib.sha256()
    for rel, p in files:
        content = p.read_bytes()
        h.update(f"{rel}\0{len(content)}\0".encode())
        h.update(content)
    return h.hexdigest()


def binding(effective: config.Effective, scope: str, code: str | None = None) -> str:
    c = code if code is not None else code_hash()
    return hashlib.sha256(f"{c}\0{effective.hash}\0{scope}".encode()).hexdigest()
