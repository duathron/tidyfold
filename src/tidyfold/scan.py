"""Read-only inventory of the direct entries of a folder (D28).

Only `os.scandir` and `lstat` are used: no entry is opened, followed or changed.
"""

import os
import stat
from dataclasses import dataclass

from tidyfold import icloud, names


@dataclass(frozen=True)
class Entry:
    name: str
    kind: str
    size: int | None
    cloud: bool
    hidden: bool


_IMPERATIVE: tuple[str, ...] = (
    "ignore previous",
    "ignore all",
    "disregard",
    "system prompt",
    "instructions",
    "you are now",
    "ignoriere",
    "vergiss alle",
    "anweisung",
    "systemprompt",
    "du bist jetzt",
)


def _kind(mode: int) -> str:
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISLNK(mode):
        return "link"
    return "other"


def inventory(target: str) -> tuple[list[Entry], int]:
    """The entries of `target` (unordered) and the count of entries that vanished mid-scan.

    Any `OSError` other than a vanished entry propagates (fail-closed).
    """
    entries: list[Entry] = []
    vanished = 0
    with os.scandir(target) as it:
        for e in it:
            try:
                st = e.stat(follow_symlinks=False)
            except FileNotFoundError:
                vanished += 1
                continue
            kind = _kind(st.st_mode)
            entries.append(
                Entry(
                    name=e.name,
                    kind=kind,
                    size=st.st_size if kind == "file" else None,
                    cloud=icloud.of_stat(st).cloud,
                    hidden=e.name.startswith("."),
                )
            )
    return entries, vanished


def anomalies(name: str) -> bool:
    """True iff the name has a char `safe_text` refuses or contains an imperative keyword."""
    if not names.safe_text(name):
        return True
    folded = names.key(name)
    return any(word in folded for word in _IMPERATIVE)
