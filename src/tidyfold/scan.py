"""Read-only inventory of the direct entries of a folder (D28).

Only `os.scandir` and `lstat` are used: no entry is opened, followed or changed.
"""

import argparse
import os
import re
import stat
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from tidyfold import cli, icloud, lock, names, view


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
    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with os.scandir(fd) as it:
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
    finally:
        os.close(fd)
    return entries, vanished


_SEPARATORS = re.compile(r"[\s_.-]+")


def _fold(name: str) -> str:
    """Compare form: NFKC, `names.key`, every run of whitespace, `_`, `-`, `.` as one space."""
    return _SEPARATORS.sub(" ", names.key(unicodedata.normalize("NFKC", name)))


def anomalies(name: str) -> bool:
    """True iff the name has a char `safe_text` refuses or contains an imperative keyword.

    `safe_text` sees the NFC form, so a decomposed umlaut is not an anomaly. The keywords are looked up in `_fold(name)`; other evasions (S-R7) are not covered.
    """
    if not names.safe_text(unicodedata.normalize("NFC", name)):
        return True
    folded = _fold(name)
    return any(word in folded for word in _IMPERATIVE)


class ScanError(view.UserError):
    private_text = "target folder unusable"


def register(reg) -> None:
    p = reg.add(
        "scan",
        mutating=False,
        help="list the entries of a folder (read-only)",
        sample=lambda d: [["scan", str(d)]],
        shows_names=True,
    )
    p.add_argument("target")
    p.set_defaults(func=_run)


def _target_error(target: str) -> ScanError:
    if not os.path.lexists(target):
        return ScanError("target folder not found")
    if not os.path.isdir(target):
        return ScanError("target is not a folder")
    return ScanError("cannot read target folder")


def _run(args: argparse.Namespace) -> int:
    if args.target == "":
        raise ScanError("no target folder given")
    try:
        real, _key = lock.resolve(Path(args.target))
    except lock.BadTarget as e:
        raise _target_error(args.target) from e
    try:
        entries, vanished = inventory(real)
    except OSError as e:
        raise ScanError("cannot read target folder") from e
    rows = [
        {
            "name": args.view.for_claude(e.name),
            "kind": e.kind,
            "size": e.size,
            "cloud": e.cloud,
            "hidden": e.hidden,
            "anomaly": anomalies(e.name),
        }
        for e in entries
    ]
    rows.sort(key=lambda r: r["name"])
    counts = {
        "entries": len(rows),
        "files": sum(r["kind"] == "file" for r in rows),
        "dirs": sum(r["kind"] == "dir" for r in rows),
        "links": sum(r["kind"] == "link" for r in rows),
        "other": sum(r["kind"] == "other" for r in rows),
        "cloud": sum(r["cloud"] for r in rows),
        "hidden": sum(r["hidden"] for r in rows),
        "anomalies": sum(r["anomaly"] for r in rows),
        "vanished": vanished,
    }
    cli.emit({"entries": rows, "counts": counts})
    return 0
