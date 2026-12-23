"""Approval (A14b): the user's yes, stored as one digest per row.

A digest covers every field that decides the move and the target folder. `ready` is true only if
the digest of the row as it is now was approved, so a changed row is not approved any more while
unchanged rows stay so.

On macOS the yes comes only from a dialog that the user clicks; its text holds counts, category
folder names and hash prefixes, never an entry name or a path. Elsewhere it is `--hash` with the
value `review` printed. Anything but a clear yes is "not approved".
"""

import argparse
import hashlib
import json
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path, PurePosixPath
from typing import ClassVar

from tidyfold import cli, datafs, names, paths, plan, review, strictjson, view
from tidyfold import run as runs

_FORMAT = 1
_NOT_APPROVED = 5
_KEYS = {"format", "time", "method", "hash", "digests"}

DIGEST_FIELDS = ("src", "kind", "dev", "ino", "size", "mtime_ns", "dst", "how", "whole")
"""The fields of `plan.Row` that decide what a move does."""

_OSASCRIPT = "/usr/bin/osascript"
_GIVE_UP = 300
_LINES = 15  # destinations one per line; more of them share lines
_WIDTH = 40  # characters of one line of the dialog, taken low
_MAX_ROWS = 30  # lines the dialog may need, so that its buttons stay on a laptop screen
_TOO_LONG = (
    "too many folders to show in one dialog; approve in smaller parts by skipping rows "
    "(answer RUN --row N --skip) and approving again"
)
_SCRIPT = f"""on run argv
set reply to display dialog (item 1 of argv) with title "tidyfold" buttons {{"Cancel", "Approve"}} default button "Cancel" cancel button "Cancel" with icon caution giving up after {_GIVE_UP}
if gave up of reply then return "timeout"
return button returned of reply
end run"""


class ApproveError(view.UserError):
    private_text: ClassVar[str] = "the list cannot be approved"


def digest(run: runs.Bare, row: plan.Row) -> str:
    values = asdict(row)
    fields = {name: values[name] for name in DIGEST_FIELDS}
    data = json.dumps(
        {"target": list(run.key), **fields}, sort_keys=True, separators=(",", ":")
    ).encode("ascii")
    return hashlib.sha256(data).hexdigest()


def _rel(run: runs.Bare) -> PurePosixPath:
    return run.rel / "private" / "approval.json"


def _write(root: Path, run: runs.Bare, method: str, listed: str, digests: list[str]) -> None:
    record = {
        "format": _FORMAT,
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "method": method,
        "hash": listed,
        "digests": digests,
    }
    try:
        datafs.atomic_write(root, _rel(run), json.dumps(record, sort_keys=True).encode("ascii"))
    except (OSError, ValueError) as e:
        raise ApproveError("cannot write the approval") from e


def clear(root: Path, bare: runs.Bare) -> None:
    """Nothing is approved any more."""
    _write(root, bare, "cleared", "", [])


def _approved(run: runs.Bare) -> list[str]:
    """The digests of a usable approval; none if the file is missing, damaged or foreign."""
    try:
        got = datafs.read(run.root, _rel(run))
        record = None if got is None else strictjson.loads(got[0])
    except (OSError, ValueError):
        return []
    if not isinstance(record, dict) or record.keys() != _KEYS:
        return []
    if type(record["format"]) is not int or record["format"] != _FORMAT:
        return []
    methods = ("dialog",) if sys.platform == "darwin" else ("dialog", "hash")
    if record["method"] not in methods:
        return []
    found = record["digests"]
    if not isinstance(found, list) or not all(type(d) is str for d in found):
        return []
    return found


def ready(run: runs.Bare, row: plan.Row) -> bool:
    """The row is movable and was approved exactly as it is now."""
    return review.movable(row) and digest(run, row) in _approved(run)


def dialog(text: str) -> bool:
    """True only if the user clicked "Approve". `text` goes to the script as an argument."""
    try:
        done = subprocess.run(
            [_OSASCRIPT, "-e", _SCRIPT, text],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_GIVE_UP + 30,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return done.returncode == 0 and done.stdout == b"Approve\n"


def _shown(name: str) -> str:
    return "".join(c if names.safe_text(c) else "?" for c in name)


def _destinations(going: Sequence[tuple[str, int]]) -> list[str]:
    """Every destination with its count; none is left out."""
    if len(going) <= _LINES:
        return [f"{count}  to  {_shown(dst)}" for dst, count in going]
    lines = [""]
    for dst, count in going:
        part = f"{_shown(dst)} ({count})"
        if lines[-1] and len(lines[-1]) + len(part) + 2 > _WIDTH:
            lines.append(part)
        else:
            lines[-1] = f"{lines[-1]}, {part}" if lines[-1] else part
    return lines


def message(run: runs.Bare, rows: Sequence[plan.Row], listed: str) -> str:
    """What the dialog shows: numbers, category folders and hash prefixes.

    Raises `ApproveError` if it would be too long for a screen; nothing is ever shortened.
    """
    folders = sum(row.kind == "dir" for row in rows)
    going = sorted(Counter(row.dst for row in rows).items())
    lines = [f"Move {len(rows) - folders} files and {folders} folders?", ""]
    lines += _destinations(going)
    target = hashlib.sha256(f"{run.key[0]}:{run.key[1]}".encode("ascii")).hexdigest()
    lines += [
        "",
        f"Unsure entries: {sum(not row.sure for row in rows)}",
        f"List {listed[:12]}, folder {target[:12]}",
    ]
    if sum(1 + max(len(line) - 1, 0) // _WIDTH for line in lines) > _MAX_ROWS:
        raise ApproveError(_TOO_LONG)
    return "\n".join(lines)


def _current(run: runs.Run) -> tuple[list[plan.Row], str]:
    rows = review.ready_rows(review.check(run))
    return rows, review.list_hash(run, rows)


def _refuse(reason: str) -> int:
    cli.emit({"approved": False, "reason": reason})
    return _NOT_APPROVED


def _approve_held(run: runs.Run, given: str | None) -> int:
    clear(run.root, run)  # whatever happens now, an earlier yes does not hold any more
    review.refuse_unread_edits(run)
    mac = sys.platform == "darwin"
    if mac and given is not None:
        raise ApproveError("--hash is not accepted on macOS; approve in the dialog")
    rows, listed = _current(run)
    if not rows:
        raise ApproveError("there is nothing to approve; see review")
    if mac:
        if dialog(message(run, rows, listed)) is not True:
            return _refuse("not confirmed in the dialog")
        review.refuse_unread_edits(run)  # saved while the dialog was open
        rows, now = _current(run)
        if now != listed:
            return _refuse("the list changed while the dialog was open; run review again")
    elif given != listed:
        return _refuse("--hash must be the hash that review printed")
    method = "dialog" if mac else "hash"
    _write(run.root, run, method, listed, sorted(digest(run, row) for row in rows))
    cli.emit({"approved": True, "rows": len(rows), "hash": listed, "method": method})
    return 0


def _approve(args: argparse.Namespace) -> int:
    try:
        root = cli.data_dir()
    except paths.UnsafeDataRoot as e:
        raise ApproveError("data directory unusable") from e
    run = runs.load(root, args.run)
    runs.use_view(args, run)
    with plan.hold(run):
        return _approve_held(run, args.hash)


def _sample(folder: Path) -> list[list[str]]:
    steps = [
        ["categories", "--init", "de"],
        ["start", str(folder), "--set", "young_seconds=0"],
        ["plan", "{run}"],
    ]
    if sys.platform == "darwin":
        return [*steps, ["approve", "{run}"]]
    return [*steps, ["review", "{run}"], ["approve", "{run}", "--hash", "{hash}"]]


def register(reg) -> None:
    p = reg.add(
        "approve",
        mutating=False,
        help="approve the reviewed list, on macOS in a dialog",
        sample=_sample,
        shows_names=False,
    )
    p.add_argument("run")
    p.add_argument("--hash", metavar="HASH", help="not on macOS: the value review printed")
    p.set_defaults(func=_approve)
