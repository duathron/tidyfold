"""Derived guard helpers (AST/tree checks) shared by guard tests."""

from pathlib import Path


def subpackage_dirs(root: Path) -> list[Path]:
    """Every directory directly in ``root`` except ``__pycache__``."""
    return sorted(p for p in root.iterdir() if p.is_dir() and p.name != "__pycache__")
