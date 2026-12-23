"""The journal of a run (A15a, A16): line shapes, strict reading and `settle`, for move and undo.

Every change of the user's folder has an `intent` line before it and a `done` or `failed` line
after it (`change`). A line stands alone: full paths relative to the target, the identity of the
object, never a row number.

`settle` closes the intents that a stopped command left open, by looking at the folder, one rule
per op. What fits neither "happened" nor "did not happen" stays open: it is reported and nothing
is touched. While an intent is open no second one with the same op and paths can be written
(`Unsettled`), so a later line cannot hide it. A folder found after an unfinished `mkdir`, empty
and owned by the user, counts as made by tidyfold.

A stop around a move leaves one of these, and `settle` answers each:

- entry still at its start: failed (also after it was moved back, before the `failed` line);
- entry at the path it was to go to: done;
- edited in place since (same object, other size or time), the other name free: the same answers;
  the line keeps the planned size and time, so `undo` judges the edit as after any move;
- neither name holds the object (a folder on either side was taken away or swapped, the entry
  was replaced by an atomic save): stays open and is reported; once it is back, a later call
  settles.

The `done` line of a move made while the command runs also holds `ctime_ns`, read right after the
rename: with it `plan.young_seconds_for` tells our rename from a later change. A line without it
(written by `settle`, or for an entry someone else moved back) claims nothing.

`effects` is what is still in force: moves, made folders and removed folders that no `undo_*`
line has taken back.

A damaged journal is never set aside: the command stops. In a dry run nothing is written; the
lines are kept in memory so that both kinds of run see the same state.
"""

import contextlib
import errno
import fcntl
import os
import stat
import sys
import time
import unicodedata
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
LOST = ("stranded", "swapped", "unsettled")  # reasons for which the entry is searched for
_FULL = (errno.ENOSPC, errno.EDQUOT)
_PC_CASE_SENSITIVE = 11  # macOS <unistd.h>; `os.pathconf_names` does not list it


class JournalError(view.UserError):
    private_text = "the journal of the run cannot be used; nothing more was changed"


class Unsettled(view.UserError):
    private_text = "an earlier change of this entry is not settled; nothing was done with it"


class Stranded(view.UserError):
    """An entry was moved, the move did not hold and it is not back at its path; `now` is where
    it is, None if that is not known."""

    private_text = "an entry is not back where it was; its change stays open in the journal"

    def __init__(self, now: str | None = None) -> None:
        super().__init__(self.private_text)
        self.now = now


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
    ctime_ns: int | None = None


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
    if entry.keys() - {"ctime_ns"} != _KEYS:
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
    if "ctime_ns" in entry:
        numbers.append(line.ctime_ns)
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
    if any(_slot(other) == _slot(entry) for other in pending(log.entries)):
        raise Unsettled(Unsettled.private_text)
    log.add(entry)
    try:
        got = act() if act is not None else None
    except Stranded:
        raise  # the intent stays open: nothing is true about this entry that a line could say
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


_KIND_OF = {stat.S_IFREG: "file", stat.S_IFDIR: "dir", stat.S_IFLNK: "link"}


def identity_of(st: os.stat_result) -> dict:
    """The identity fields of a journal line for what `st` describes."""
    return {
        "dev": st.st_dev,
        "ino": st.st_ino,
        "kind": _KIND_OF.get(stat.S_IFMT(st.st_mode), "other"),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
    }


def _same_object(st: os.stat_result | None, dev: int, ino: int) -> bool:
    return st is not None and (st.st_dev, st.st_ino) == (dev, ino)


def _at(root_fd: int, path: str | None, view: "Below | None" = None) -> os.stat_result | None:
    if path is None:
        return None
    try:
        return view.lookup(path) if view else lookup(root_fd, path)
    except (OSError, folders.FolderRefused):
        return None


def whereabouts(
    root_fd: int,
    src: str | None,
    dst: str | None,
    dev,
    ino,
    *,
    replaced: bool = False,
    view: "Below | None" = None,
) -> str | None:
    """The path where the entry is, as far as the two names of a line can tell.

    The name that holds the object; with `replaced`, else the one name that holds anything at
    all (the object was replaced there); else None.
    """
    found = [(path, st) for path in (dst, src) if (st := _at(root_fd, path, view)) is not None]
    for path, st in found:
        if _same_object(st, dev, ino):
            return path
    return found[0][0] if replaced and len(found) == 1 else None


def path_of(fd: int) -> str | None:
    """Where the open folder `fd` is now."""
    try:
        if sys.platform == "darwin":
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
            return os.fsdecode(raw.split(b"\0", 1)[0])
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None


def seen_at(root_fd: int, fd: int, name: str, dev: int, ino: int) -> str | None:
    """The path of `name` in the open folder `fd` if that is the entry: relative to the target,
    absolute if the folder is outside it, None if it cannot be told."""
    try:
        st = stat_at(fd, name)
    except OSError:
        return None
    folder, root = path_of(fd), path_of(root_fd)
    if not _same_object(st, dev, ino) or folder is None or root is None:
        return None
    path = os.path.join(folder, name)
    return path.removeprefix(root + os.sep)


def find(root_fd: int, dev: int, ino: int) -> str | None:
    """Search the target for the object; its path, or None. Only for an entry that is lost."""
    for base, dirs, files, fd in os.fwalk(".", dir_fd=root_fd):
        below = []
        for name in [*dirs, *files]:
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except OSError:
                continue
            if _same_object(st, dev, ino):
                return os.path.normpath(os.path.join(base, name))
            if name in dirs and st.st_dev == dev:
                below.append(name)
        dirs[:] = below
    return None


def why_open(root_fd: int, entry: Mapping) -> str:
    """The reason reported for an intent that `settle` leaves open."""
    if entry["op"] in _TWO_PATHS:
        there = [st for p in (entry["src"], entry["dst"]) if (st := _at(root_fd, p)) is not None]
        if len(there) == 1 and not _same_object(there[0], entry["dev"], entry["ino"]):
            return "unsettled_replaced"
    return "unsettled"


def lookup(root_fd: int, path: str) -> os.stat_result | None:
    """lstat of `path` below the target; None if it or a folder above it does not exist."""
    try:
        with parent(root_fd, path) as (fd, name):
            return stat_at(fd, name)
    except FileNotFoundError:
        return None


def _ignores_case(root_fd: int) -> bool:
    if sys.platform == "darwin":
        try:
            return os.fpathconf(root_fd, _PC_CASE_SENSITIVE) == 0
        except (OSError, ValueError):
            return True  # the default of macOS
    # elsewhere the volume is asked: does a name in another case lead to the same entry?
    for name in listing(root_fd):
        other = name.swapcase()
        if other != name:
            st, twin = stat_at(root_fd, name), stat_at(root_fd, other)
            return twin is not None and st is not None and _same_object(twin, st.st_dev, st.st_ino)
    return False


def folding(root_fd: int) -> Callable[[str], str]:
    """The names the volume of the target treats as one give the same result.

    macOS volumes ignore the Unicode form of a name and, by default, its case. Elsewhere names
    are bytes unless the volume ignores case.
    """
    if _ignores_case(root_fd):

        def fold(name: str) -> str:
            folded = unicodedata.normalize("NFD", name).casefold()
            return unicodedata.normalize("NFD", folded)

        return fold
    if sys.platform == "darwin":
        return lambda name: unicodedata.normalize("NFD", name)
    return lambda name: name


@dataclass(eq=False)
class _Made:
    """A folder that the dry run would make."""

    mode: int


class Below:
    """What is where below the target: what `move` and `undo` ask before each step.

    With `virtual` (the dry run) it is the disk as the steps so far would leave it: `move`, `mkdir`
    and `remove` say what a step would do, and a folder takes its content along when it moves.
    Without, the disk answers and those three do nothing: the step has changed the disk itself.

    A node is the path on the disk of an object (where it really is) or a `_Made` folder.
    """

    def __init__(self, root_fd: int, *, virtual: bool) -> None:
        self.root_fd, self.virtual = root_fd, virtual
        self._fold = folding(root_fd) if virtual else str
        # folder -> folded name -> (name, node or None for "gone")
        self._edits: dict[object, dict[str, tuple[str, object]]] = {}

    def _folder(self, node: object) -> object:
        """The key of a folder in `_edits`: two spellings of one path are one folder."""
        if isinstance(node, str):
            return "/".join(self._fold(part) for part in node.split("/"))
        return node

    def _child(self, node: object, name: str) -> object:
        edits, folded = self._edits.get(self._folder(node), {}), self._fold(name)
        if folded in edits:
            return edits[folded][1]
        if isinstance(node, _Made):
            return None
        path = f"{node}/{name}" if node else name
        return path if lookup(self.root_fd, path) is not None else None

    def _node(self, path: str) -> object:
        node: object = ""
        for name in path.split("/") if path else ():
            node = self._child(node, name)
            if node is None:
                break
        return node

    def real(self, path: str) -> str | None:
        """Where on the disk the object at `path` is; None if there is none yet or no more."""
        if not self.virtual:
            return path
        node = self._node(path)
        return node if isinstance(node, str) else None

    def lookup(self, path: str) -> os.stat_result | None:
        """As `lookup`; a folder that is not made yet has no identity."""
        if not self.virtual:
            return lookup(self.root_fd, path)
        node = self._node(path)
        if node is None:
            return None
        if isinstance(node, _Made):
            return os.stat_result((stat.S_IFDIR | node.mode, 0, 0, 1, os.geteuid(), 0, 0, 0, 0, 0))
        return lookup(self.root_fd, node) if node else os.fstat(self.root_fd)

    def listing(self, path: str) -> list[str]:
        """The names in the folder `path`."""
        node = self._node(path) if self.virtual else path
        found: set[str] = set()
        if isinstance(node, str):
            fd = folders.dir_chain(self.root_fd, node)
            try:
                found = set(listing(fd))
            finally:
                os.close(fd)
        edits = self._edits.get(self._folder(node), {})
        found = {name for name in found if self._fold(name) not in edits}
        found |= {name for name, child in edits.values() if child is not None}
        return sorted(found)

    def _put(self, path: str, node: object) -> None:
        above, _, name = path.rpartition("/")
        edits = self._edits.setdefault(self._folder(self._node(above)), {})
        edits[self._fold(name)] = name, node

    def move(self, src: str, dst: str) -> None:
        if self.virtual:
            node = self._node(src)
            self._put(src, None)
            self._put(dst, node)

    def mkdir(self, path: str, mode: int) -> None:
        if self.virtual:
            self._put(path, _Made(mode))

    def remove(self, path: str) -> None:
        if self.virtual:
            self._put(path, None)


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


def _moved(root_fd: int, start: str, end: str, line: Line) -> Outcome:
    """Did the entry get from `start` to `end`? None if the folder cannot tell."""
    there, behind = lookup(root_fd, start), lookup(root_fd, end)
    at_start = there is not None and plan.same_identity(line, there)
    at_end = behind is not None and plan.same_identity(line, behind)
    if at_start != at_end:
        return ("done" if at_end else "failed"), {}
    if at_start:
        return None
    # edited in place since: the same object, and the other name is free
    for st, other, state in ((behind, there, "done"), (there, behind, "failed")):
        if other is None and st is not None:
            found = identity_of(st)
            if (found["dev"], found["ino"], found["kind"]) == (line.dev, line.ino, line.kind):
                return state, {}
    return None


def _settle_move(root_fd: int, line: Line) -> Outcome:
    return _moved(root_fd, line.src, line.dst, line)


def _settle_undo_move(root_fd: int, line: Line) -> Outcome:
    return _moved(root_fd, line.dst, line.src, line)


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
    # Nothing is removed on the strength of a guess: a folder with another mode stays, `undo`
    # reports it, and the next call counts it as restored once the mode is right.
    st = lookup(root_fd, line.src)
    whole = st is not None and stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == line.mode
    return ("done" if whole else "failed"), {}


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


def _slot(entry: Mapping) -> tuple:
    return entry["op"], entry["src"], entry["dst"]


def pending(entries: Sequence[dict]) -> list[dict]:
    """The intents without a later `done` or `failed` line."""
    open_ones: dict[tuple, dict] = {}
    for entry in entries:
        key = _slot(entry)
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
