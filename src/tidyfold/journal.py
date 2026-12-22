"""The journal of a run (A15a, A16): line shapes, strict reading and `settle`, for move and undo.

Every change of the user's folder has an `intent` line before it and a `done` or `failed` line
after it (`change`). A line stands alone: full paths relative to the target, the identity of the
object, never a row number.

`settle` closes the intents that a stopped command left open, by looking at the folder, one rule
per op. What fits neither "happened" nor "did not happen" stays open: it is reported and nothing
is touched. A folder found after an unfinished `mkdir`, empty and owned by the user, counts as
made by tidyfold.

`effects` is what is still in force: moves, made folders and removed folders that no `undo_*`
line has taken back.

A damaged journal is never set aside: the command stops. In a dry run nothing is written; the
lines are kept in memory so that both kinds of run see the same state.
"""

import contextlib
import errno
import os
import stat
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass

from tidyfold import folders, fsguard, ledger, plan, view
from tidyfold import run as runs

DS_STORE = ".DS_Store"

_OPS = ("move", "mkdir", "rmdir", "ds_store", "undo_move", "undo_mkdir", "undo_rmdir")
_STATES = ("intent", "done", "failed")
_KINDS = ("file", "dir", "link", "other")
_KEYS = frozenset(
    ("op", "state", "src", "dst", "dev", "ino", "kind", "size", "mtime_ns", "mode", "whole", "time")
)
_TWO_PATHS = ("move", "undo_move")
_DST_ONLY = ("mkdir", "undo_mkdir")
_FULL = (errno.ENOSPC, errno.EDQUOT)


class JournalError(view.UserError):
    private_text = "the journal of the run cannot be used; nothing more was changed"


class Stopped(view.UserError):
    """The command cannot go on; what is done stays done and journalled."""

    private_text = "stopped; what was done before is kept in the journal"


@dataclass(frozen=True)
class Line:
    op: str
    state: str
    src: str | None
    dst: str | None
    dev: int | None
    ino: int | None
    kind: str
    size: int | None
    mtime_ns: int | None
    mode: int | None
    whole: bool
    time: str


def record(
    op: str,
    state: str = "intent",
    *,
    src: str | None = None,
    dst: str | None = None,
    dev: int | None = None,
    ino: int | None = None,
    kind: str = "dir",
    size: int | None = None,
    mtime_ns: int | None = None,
    mode: int | None = None,
    whole: bool = False,
) -> dict:
    return {
        "op": op,
        "state": state,
        "src": src,
        "dst": dst,
        "dev": dev,
        "ino": ino,
        "kind": kind,
        "size": size,
        "mtime_ns": mtime_ns,
        "mode": mode,
        "whole": whole,
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }


# strict reading


def _relative(path: object) -> bool:
    return (
        type(path) is str
        and "\0" not in path
        and all(part not in ("", ".", "..") for part in path.split("/"))
    )


def parse(entry: Mapping) -> Line:
    """The line `entry` as written by `record`; any other shape is a damaged journal."""
    if entry.keys() != _KEYS:
        raise JournalError("a journal line does not have the expected fields")
    line = Line(**entry)
    op = line.op
    if op not in _OPS or line.state not in _STATES or line.kind not in _KINDS:
        raise JournalError("a journal line has an unknown value")
    if type(line.whole) is not bool or type(line.time) is not str:
        raise JournalError("a journal line has a wrong type")
    paths = (
        (op not in _DST_ONLY, line.src),
        (op in _TWO_PATHS or op in _DST_ONLY, line.dst),
    )
    if not all(_relative(path) if wanted else path is None for wanted, path in paths):
        raise JournalError("a journal line has a wrong path")
    numbers = [line.dev, line.ino]
    if op == "mkdir" and line.state != "done":
        numbers = [n for n in numbers if n is not None]
    if op in _TWO_PATHS:
        numbers += [line.size, line.mtime_ns]
    if op in ("rmdir", "undo_rmdir"):
        numbers.append(line.mode)
    if any(type(n) is not int for n in numbers):
        raise JournalError("a journal line lacks a number")
    return line


# writing


class Journal:
    """The lines of a run. With `write` false (dry run) new lines stay in memory."""

    def __init__(self, run: runs.Bare, root_fd: int, *, write: bool) -> None:
        self.root_fd = root_fd
        self._book = run.open_journal() if write else None
        self.entries: list[dict] = list(self._book.entries if self._book else run.read_journal())
        for entry in self.entries:
            parse(entry)

    def add(self, entry: dict) -> None:
        if self._book is not None:
            try:
                self._book.append(entry)
            except (ledger.LedgerError, ValueError, OSError) as e:
                raise JournalError("cannot write the journal; the command stopped") from e
        self.entries.append(entry)


def change(
    log: Journal,
    entry: dict,
    act: Callable[[], Mapping | None] | None,
    after: Callable[[], Mapping] | None = None,
) -> dict:
    """Journal `entry` as intent, run `act`, journal what happened; returns the `done` line.

    `act` None is the dry run. `act` may return fields of the done line. `after` reads them when
    the change happened but could not be made durable. An OSError does not say whether the
    change happened: the folder is asked, as `settle` does.
    """
    log.add(entry)
    try:
        got = act() if act is not None else None
    except fsguard.NotDurable as e:
        found: Mapping = {}
        if after is not None:
            with contextlib.suppress(OSError):
                found = after()
        if after is None or found:  # else the intent stays open for `settle`
            log.add({**entry, "state": "done", **found})
        raise Stopped(e.private_text) from e
    except (OSError, view.UserError) as e:
        if isinstance(e, view.UserError | FileExistsError):
            log.add({**entry, "state": "failed"})
        else:
            _close(log, entry)
        if isinstance(e, OSError) and e.errno in _FULL:
            raise Stopped("the disk is full; the command stopped") from e
        raise
    done = {**entry, "state": "done", **(got or {})}
    log.add(done)
    return done


# looking at the folder


@contextlib.contextmanager
def parent(
    root_fd: int,
    path: str,
    check: Callable[[int, str, os.stat_result], None] | None = None,
) -> Iterator[tuple[int, str]]:
    """(fd of the folder that holds `path`, last name)."""
    above, _, name = path.rpartition("/")
    fd = folders.dir_chain(root_fd, above, check)
    try:
        yield fd, name
    finally:
        os.close(fd)


def stat_at(fd: int, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def lookup(root_fd: int, path: str) -> os.stat_result | None:
    """lstat of `path` below the target; None if it or a folder above it does not exist."""
    try:
        with parent(root_fd, path) as (fd, name):
            return stat_at(fd, name)
    except FileNotFoundError:
        return None


def listing(fd: int) -> list[str]:
    """The names in the open folder, through a new fd: an older one may give old names."""
    fresh = os.open(".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC, dir_fd=fd)
    try:
        return os.listdir(fresh)
    finally:
        os.close(fresh)


def _empty_own(root_fd: int, path: str, st: os.stat_result) -> bool:
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid():
        return False
    fd = folders.dir_chain(root_fd, path)
    try:
        return set(listing(fd)) <= {DS_STORE}
    finally:
        os.close(fd)


# settle: one rule per op; ("done" | "failed", fields) or None for "cannot tell"

Outcome = tuple[str, dict] | None


def _holds(root_fd: int, path: str, line: Line) -> bool:
    st = lookup(root_fd, path)
    return st is not None and plan.same_identity(line, st)


def _moved(before: bool, behind: bool) -> Outcome:
    """`before`: the entry is where it started. `behind`: it is where it was to go."""
    if before == behind:
        return None
    return ("done" if behind else "failed"), {}


def _settle_move(root_fd: int, line: Line) -> Outcome:
    return _moved(_holds(root_fd, line.src, line), _holds(root_fd, line.dst, line))


def _settle_undo_move(root_fd: int, line: Line) -> Outcome:
    return _moved(_holds(root_fd, line.dst, line), _holds(root_fd, line.src, line))


def _settle_mkdir(root_fd: int, line: Line) -> Outcome:
    st = lookup(root_fd, line.dst)
    if st is None or not _empty_own(root_fd, line.dst, st):
        return "failed", {}
    return "done", {"dev": st.st_dev, "ino": st.st_ino}


def _removed(root_fd: int, path: str, line: Line) -> Outcome:
    st = lookup(root_fd, path)
    if st is None:
        return "done", {}
    return ("failed", {}) if (st.st_dev, st.st_ino) == (line.dev, line.ino) else None


def _settle_rmdir(root_fd: int, line: Line) -> Outcome:
    return _removed(root_fd, line.src, line)


def _settle_undo_mkdir(root_fd: int, line: Line) -> Outcome:
    return _removed(root_fd, line.dst, line)


def _settle_undo_rmdir(root_fd: int, line: Line) -> Outcome:
    st = lookup(root_fd, line.src)
    if st is None:
        return "failed", {}
    # without its mode the folder is not restored: the intent stays open and `undo` redoes it
    whole = stat.S_IMODE(st.st_mode) == line.mode and _empty_own(root_fd, line.src, st)
    return ("done", {}) if whole else None


def _settle_ds_store(root_fd: int, line: Line) -> Outcome:
    return ("done" if lookup(root_fd, line.src) is None else "failed"), {}


_SETTLE = {
    "move": _settle_move,
    "mkdir": _settle_mkdir,
    "rmdir": _settle_rmdir,
    "ds_store": _settle_ds_store,
    "undo_move": _settle_undo_move,
    "undo_mkdir": _settle_undo_mkdir,
    "undo_rmdir": _settle_undo_rmdir,
}


def pending(entries: Sequence[dict]) -> list[dict]:
    """The intents without a later `done` or `failed` line."""
    open_ones: dict[tuple, dict] = {}
    for entry in entries:
        key = entry["op"], entry["src"], entry["dst"]
        if entry["state"] == "intent":
            open_ones[key] = entry
        else:
            open_ones.pop(key, None)
    return list(open_ones.values())


def _close(log: Journal, entry: dict) -> bool:
    """Write what the folder says about this intent; False (and no line) if it cannot tell."""
    line = parse(entry)
    try:
        outcome = _SETTLE[line.op](log.root_fd, line)
    except (OSError, folders.FolderRefused):
        outcome = None
    if outcome is None:
        return False
    log.add({**entry, "state": outcome[0], **outcome[1]})
    return True


def settle(log: Journal) -> list[dict]:
    """Close every open intent that the folder can answer; returns the others."""
    return [entry for entry in pending(log.entries) if not _close(log, entry)]


def effects(entries: Sequence[dict]) -> list[dict]:
    """The `done` lines of move, mkdir and rmdir that are still in force, oldest first."""
    standing: list[dict] = []

    def key(entry: dict, op: str) -> tuple:
        return op, entry["src"], entry["dst"], entry["dev"], entry["ino"]

    for entry in entries:
        op = entry["op"]
        if entry["state"] != "done" or op == "ds_store":
            continue
        if not op.startswith("undo_"):
            standing.append(entry)
            continue
        wanted = key(entry, op.removeprefix("undo_"))
        for i in range(len(standing) - 1, -1, -1):
            if key(standing[i], standing[i]["op"]) == wanted:
                del standing[i]
                break
    return standing
