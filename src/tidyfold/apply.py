"""The `move` command (A15a) and the removal of emptied folders (A15b).

Per row, in this order: the lock is still ours, the row is approved as it is now, the entry is the
planned one (`plan.same_identity`), `protect` allows it, `collision` allows the destination, both
folders are reached by `folders.dir_chain`, then `intent`, `move_noreplace`, `done`. One row that
cannot move never stops the others; a lost lock, the journal, a full disk or a change that could
not be made durable stop the command. Every check that needs no write runs before a category
folder is made. The dry run does the same and writes nothing.

At the end the folders the user opened and tidyfold moved something out of are removed if
`prune_eligible` says so, deepest first.

The rename itself is `shift`, for move and undo: the two folders are opened and judged, must be
the ones the decision was made on, and after the rename the path from the root must still lead to
the destination folder with our entry in it; else the entry is moved back. What remains: a folder
that another program takes away after that check takes its content along, like any folder.
"""

import argparse
import contextlib
import ctypes
import errno
import os
import stat
import sys
import time
from collections import Counter
from collections.abc import Collection, Iterator
from pathlib import Path

from tidyfold import (
    approve,
    cli,
    collision,
    folders,
    fsguard,
    journal,
    lock,
    names,
    paths,
    plan,
    protect,
    review,
    taxonomy,
    view,
)
from tidyfold import run as runs

_LEFT_CAP = 200  # entries named in the output
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_LOCKED_FLAGS = stat.UF_IMMUTABLE | stat.UF_APPEND | stat.SF_IMMUTABLE | stat.SF_APPEND
_SYSTEM_FLAGS = 0x20 | 0x40  # macOS UF_COMPRESSED, UF_TRACKED: set by the system itself
_SYSTEM_XATTRS = frozenset(
    {"com.apple.provenance", "com.apple.macl", "com.apple.quarantine", "security.selinux"}
)
_ACL_EXTENDED = 0x100  # macOS <sys/acl.h>


class MoveError(view.UserError):
    private_text = "nothing can be moved: the folder or the run is not as expected"


class MovedBack(view.UserError):
    """A rename did not pass the check after it and was taken back; `reason` for the report."""

    private_text = "a move did not hold and was taken back"

    def __init__(self, reason: str) -> None:
        super().__init__(self.private_text)
        self.reason = reason


# the one rename


def _key(st: os.stat_result) -> tuple[int, int]:
    return st.st_dev, st.st_ino


@contextlib.contextmanager
def _same_folder(root_fd: int, folder: str, known: tuple[int, int], judge) -> Iterator[int]:
    """The fd a rename uses: `judge` saw every component on the way to it, and the folder is
    still the object `known`."""
    fd = folders.dir_chain(root_fd, folder, judge)
    try:
        if _key(os.fstat(fd)) != known:
            raise folders.FolderRefused
        yield fd
    finally:
        os.close(fd)


def _leads_to(root_fd: int, folder: str, fd: int) -> bool:
    """Does the path from the root still lead to the folder open as `fd`?"""
    try:
        now = folders.dir_chain(root_fd, folder)
        try:
            return _key(os.fstat(now)) == _key(os.fstat(fd))
        finally:
            os.close(now)
    except (OSError, folders.FolderRefused):
        return False


def shift(
    log: journal.Journal,
    entry: dict,
    root_fd: int,
    line,
    source: tuple[str, tuple[int, int]],
    target: tuple[str, tuple[int, int]],
    judges: tuple = (None, None),
) -> dict:
    """Move one entry without replacing, journalled; `done` only for a move that holds.

    `source` and `target` are (path of the entry, identity of its folder as judged), `line` has
    the identity of the entry. Returns the `done` line. A move holds only if both folders are
    still reached from the root and the entry is at its new name. Else it is taken back into the
    folder it came from, wherever that is: `MovedBack` (journalled as failed), or
    `journal.Stranded` if it is not back at its path (the intent stays open, a later call
    settles it once the path leads to it again).
    """
    (from_folder, _, name), (to_folder, _, new) = (
        p.rpartition("/") for p in (source[0], target[0])
    )
    with (
        _same_folder(root_fd, from_folder, source[1], judges[0]) as from_fd,
        _same_folder(root_fd, to_folder, target[1], judges[1]) as to_fd,
    ):

        def wrong() -> str:
            if not _leads_to(root_fd, to_folder, to_fd):
                return "folder_changed"
            if not _leads_to(root_fd, from_folder, from_fd):
                return "folder_changed"
            try:
                st = journal.stat_at(to_fd, new)
            except OSError:
                return "folder_changed"
            return "" if st is not None and plan.same_identity(line, st) else "swapped"

        def fields() -> dict:
            st = journal.stat_at(to_fd, new)
            return {} if st is None else {"ctime_ns": st.st_ctime_ns}

        def stranded(fd: int, at: str) -> journal.Stranded:
            return journal.Stranded(journal.seen_at(root_fd, fd, at, line.dev, line.ino))

        def act() -> dict:
            fsguard.move_noreplace(from_fd, name, to_fd, new)
            reason = wrong()
            if not reason:
                return fields()
            try:
                fsguard.move_noreplace(to_fd, new, from_fd, name)
            except fsguard.NotDurable:
                raise  # taken back but not synced: `after` finds nothing, `settle` decides
            except OSError as e:
                raise stranded(to_fd, new) from e
            if not _leads_to(root_fd, from_folder, from_fd):
                raise stranded(from_fd, name)
            raise MovedBack(reason)

        def after() -> dict:
            return {} if wrong() else {"ino": line.ino, **fields()}

        return journal.change(log, entry, act, after=after)


# what a folder must be like to be removed


def _xattrs(fd: int) -> set[str]:
    """The names of the extended attributes of the open folder; OSError if not readable."""
    if sys.platform != "darwin":
        try:
            return set(os.listxattr(fd))
        except OSError as e:
            if e.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
                return set()
            raise
    libc = ctypes.CDLL(None, use_errno=True)
    libc.flistxattr.restype = ctypes.c_ssize_t
    libc.flistxattr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_int]
    buffer = ctypes.create_string_buffer(1 << 16)
    size = libc.flistxattr(fd, buffer, len(buffer), 0)
    if size < 0:
        code = ctypes.get_errno()
        if code == errno.ENOTSUP:
            return set()
        raise OSError(code, os.strerror(code))
    return {os.fsdecode(n) for n in buffer.raw[:size].split(b"\0") if n}


def _has_acl(fd: int) -> bool:
    """macOS access lists are not extended attributes; on Linux they are."""
    if sys.platform != "darwin":
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    libc.acl_get_fd_np.restype = ctypes.c_void_p
    libc.acl_get_fd_np.argtypes = [ctypes.c_int, ctypes.c_int]
    libc.acl_free.argtypes = [ctypes.c_void_p]
    ctypes.set_errno(0)
    found = libc.acl_get_fd_np(fd, _ACL_EXTENDED)
    if found:
        libc.acl_free(found)
        return True
    code = ctypes.get_errno()
    if code in (errno.ENOENT, errno.ENOTSUP, errno.EOPNOTSUPP):
        return False
    raise OSError(code, os.strerror(code))


def _group_after_restore(parent: os.stat_result) -> int:
    if sys.platform == "darwin" or parent.st_mode & stat.S_ISGID:
        return parent.st_gid
    return os.getegid()


def prune_eligible(
    parent_fd: int, fd: int, *, there: Collection[str] | None = None, restore: bool = True
) -> bool:
    """May the open folder `fd` be removed? The only decision for that; anything unclear is no.

    It must belong to the user, hold nothing but a `.DS_Store` file (`there`: what it would
    hold by then, in the dry run) and carry no attribute, access list or flag of its own. With
    `restore` it must also be one that `restore_dir` brings back as it was: no setuid, setgid or
    sticky bit and the group a new folder gets there. A folder tidyfold made needs no restore.
    """
    try:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid():
            return False
        rest = set(journal.listing(fd) if there is None else there)
        if rest - {journal.DS_STORE}:
            return False
        if rest:
            ds = os.stat(journal.DS_STORE, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISREG(ds.st_mode):
                return False
        if getattr(st, "st_flags", 0) & ~_SYSTEM_FLAGS:
            return False
        if _xattrs(fd) - _SYSTEM_XATTRS or _has_acl(fd):
            return False
        if not restore:
            return True
        return not (
            stat.S_IMODE(st.st_mode) & ~0o777
            or st.st_gid != _group_after_restore(os.fstat(parent_fd))
        )
    except OSError:
        return False


# shared by `move` and `undo`


@contextlib.contextmanager
def child(parent_fd: int, name: str) -> Iterator[int]:
    fd = os.open(name, _DIR, dir_fd=parent_fd)
    try:
        yield fd
    finally:
        os.close(fd)


def remove_folder(log: journal.Journal, op: str, parent_fd: int, fd: int, path: str, held) -> None:
    """Take away the `.DS_Store` and the empty folder `path` (open as `fd`), journalled.

    `op` is "rmdir" or "undo_mkdir"; `held` None is the dry run.
    """
    st = os.fstat(fd)
    name = path.rpartition("/")[2]
    if journal.DS_STORE in journal.listing(fd):
        ds = os.stat(journal.DS_STORE, dir_fd=fd, follow_symlinks=False)
        entry = journal.record(
            "ds_store",
            src=f"{path}/{journal.DS_STORE}",
            dev=ds.st_dev,
            ino=ds.st_ino,
            kind="file",
        )
        journal.change(log, entry, held and (lambda: _unlink_ds_store(fd)))
    where = {"src": path} if op == "rmdir" else {"dst": path}
    entry = journal.record(op, dev=st.st_dev, ino=st.st_ino, mode=stat.S_IMODE(st.st_mode), **where)
    key = (st.st_dev, st.st_ino)
    journal.change(log, entry, held and (lambda: fsguard.rmdir_at(parent_fd, name, key)))


def _unlink_ds_store(fd: int) -> None:
    fsguard.unlink_ds_store(fd)


def reason_of(e: OSError) -> str:
    return {
        errno.EEXIST: "exists",
        errno.ENOTEMPTY: "exists",
        errno.ENOENT: "vanished",
        errno.EPERM: "not_permitted",
        errno.EACCES: "not_permitted",
        errno.EROFS: "not_permitted",
        errno.EINVAL: "into_itself",
    }.get(e.errno, "os_error")


class Report:
    """Counts per reason and the entries that stay where they are."""

    def __init__(self, shown: view.View) -> None:
        self._view = shown
        self.reasons: Counter = Counter()
        self.left: list[dict] = []
        self.started = time.monotonic()
        self._kept: set[str] = set()

    def keep(
        self, path: str, reason: str, now: str | None = None, *, mode: int | None = None
    ) -> None:
        """Entry `path` was not dealt with; `now` is where it is, None if that is not known."""
        if path in self._kept:  # the first reason says more: an open intent comes first
            return
        self._kept.add(path)
        self.reasons[reason] += 1
        if len(self.left) < _LEFT_CAP:
            shown = self._view.for_claude
            # an absolute `now` is outside the target; the view takes relative paths only
            outside = now is not None and now.startswith("/")
            where = None if now is None else shown(now.lstrip("/"))
            if outside and not self._view.private:
                where = "/" + where
            item = {"name": shown(path), "reason": reason, "now": where}
            if outside:
                item["outside_target"] = True
            if mode is not None:  # the one the folder must get before a later call
                item["mode"] = f"{mode:04o}"
            self.left.append(item)

    def unsettled(self, root_fd: int, entry: dict) -> None:
        src, dst = entry["src"], entry["dst"]
        now = journal.whereabouts(root_fd, src, dst, entry["dev"], entry["ino"], replaced=True)
        if now is None and entry["op"] in ("move", "undo_move"):
            now = journal.find(root_fd, entry["dev"], entry["ino"])
        self.keep(src or dst, journal.why_open(root_fd, entry), now)

    def payload(self, run: runs.Bare, held, **counts: int) -> dict:
        return {
            "run": run.id,
            "dry_run": held is None,
            **counts,
            "reasons": dict(self.reasons),
            "left": self.left,
            "left_total": sum(self.reasons.values()),
            "seconds": round(time.monotonic() - self.started, 1),
        }


def check_target(args: argparse.Namespace, run: runs.Bare, held: lock.Lock | None) -> str:
    """The real path of the named folder; it must be the folder of the run."""
    real, key = lock.resolve(args.target)
    if key != run.key or (held is not None and held.key != run.key):
        raise MoveError("this folder is not the folder of the run")
    return real


def data_root() -> Path:
    try:
        return cli.data_dir()
    except paths.UnsafeDataRoot as e:
        raise MoveError("data directory unusable") from e


# move


class _Move:
    def __init__(self, run: runs.Run, root_fd: int, held: lock.Lock | None, log, report) -> None:
        self.run, self.root_fd, self.held, self.log, self.report = run, root_fd, held, log, report
        self.root_dev = os.fstat(root_fd).st_dev
        # entries tidyfold moved itself are not refused as too young one level deeper
        self.ours = plan.moved_by_us(log.entries)  # kept up to date as this command moves
        self.moved = self.made = self.removed = 0
        self.below = journal.Below(root_fd, virtual=held is None)

    def _judge(self, fd: int, name: str, st: os.stat_result, category: bool, young: int):
        return protect.protection(
            fd,
            name,
            st,
            root_dev=self.root_dev,
            extra=self.run.effective.values["protect_extra"],
            young_seconds=young,
            now=time.time(),
            category=category,
        )

    def _passable(self, level_folder: str):
        """`dir_chain` check on the way to a source: the level folder, then opened folders."""
        categories = len(level_folder.split("/")) if level_folder else 0
        depth = 0

        def check(fd: int, name: str, st: os.stat_result) -> None:
            nonlocal depth
            category = depth < categories
            depth += 1
            if self._judge(fd, name, st, category, 0).klass != protect.Klass.FREE:
                raise folders.FolderRefused

        return check

    def _walk(self, dst: str) -> tuple[list[str], int, int]:
        """(parts in the spelling there, how many of them exist, fd of the deepest one that is on
        the disk)."""
        parts = dst.split("/")
        fd = os.dup(self.root_fd)
        try:
            for at, part in enumerate(parts):
                found = self.below.listing("/".join(parts[:at]))
                if part not in found:
                    same = [n for n in found if names.key(n) == names.key(part)]
                    if not same:
                        return parts, at, fd
                    if len(same) > 1:
                        raise NotADirectoryError(errno.ENOTDIR, "ambiguous")
                    parts[at] = same[0]
                path = "/".join(parts[: at + 1])
                st = self.below.lookup(path)
                if st is None:  # listed, and gone since
                    raise FileNotFoundError(errno.ENOENT, "gone")
                if not stat.S_ISDIR(st.st_mode):
                    raise NotADirectoryError(errno.ENOTDIR, "not a folder")
                real = self.below.real(path)
                if real is None:  # one the dry run would make: empty, nothing to judge
                    continue
                with journal.parent(self.root_fd, real) as (above_fd, name):
                    st = os.stat(name, dir_fd=above_fd, follow_symlinks=False)
                    self._destination(above_fd, name, st)
                    below = folders.dir_chain(above_fd, name)
                os.close(fd)
                fd = below
        except BaseException:
            os.close(fd)
            raise
        return parts, len(parts), fd

    def _destination(self, fd: int, name: str, st: os.stat_result) -> None:
        """`dir_chain` check on the way to a destination."""
        if self._judge(fd, name, st, True, 0).klass != protect.Klass.FREE:
            raise folders.FolderRefused

    def _make(self, parts: list[str], exist: int, fd: int, catch_all: str) -> tuple[int, int]:
        """Make the missing part of the destination; `fd` is the deepest existing folder.

        Returns the identity of the destination folder (of no use in the dry run).
        """
        opened = []
        key = _key(os.fstat(fd))
        try:
            for at in range(exist, len(parts)):
                name, path = parts[at], "/".join(parts[: at + 1])
                entry = journal.record("mkdir", dst=path)
                made = journal.change(
                    self.log,
                    entry,
                    self.held and (lambda fd=fd, name=name: _mkdir(fd, name, catch_all)),
                    after=lambda fd=fd, name=name: _identity(fd, name),
                )
                self.made += 1
                if self.held is None:
                    self.below.mkdir(path, 0o755)
                    continue
                fd = os.open(name, _DIR, dir_fd=fd)
                opened.append(fd)
                key = _key(os.fstat(fd))
                if key != (made["dev"], made["ino"]):
                    raise folders.FolderRefused
            return key
        finally:
            for each in opened:
                os.close(each)

    def row(self, row: plan.Row) -> str:
        """Move one row; "" or the reason why it stays."""
        if row.problem:
            return row.problem
        if not review.movable(row):
            return "skipped" if row.how == "skip" else "no_destination"
        if not approve.ready(self.run, row):
            return "not_approved"
        with journal.parent(self.root_fd, row.src, self._passable(row.folder)) as (src_fd, name):
            st = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
            if not plan.same_identity(row, st):
                return "changed"
            values = self.run.effective.values
            young = plan.young_seconds_for(st, values["young_seconds"], self.ours)
            verdict = self._judge(src_fd, name, st, False, young)
            if verdict.klass in (protect.Klass.NEVER, protect.Klass.SKIP):
                return verdict.reason
            if getattr(st, "st_flags", 0) & _LOCKED_FLAGS:
                return "locked"
            try:
                parts, exist, dst_fd = self._walk(row.dst)
            except NotADirectoryError:
                return "destination_blocked"
            except folders.FolderRefused:
                return "destination_refused"
            try:
                return self._into(row, src_fd, name, parts, exist, dst_fd)
            finally:
                os.close(dst_fd)

    def _into(self, row, src_fd, name, parts, exist, dst_fd) -> str:
        folder = "/".join(parts)
        there = self.below.listing(folder) if exist == len(parts) else []
        found = collision.resolve(row, there, ())
        if found != "ok":
            return found
        for fd in (src_fd, dst_fd):
            if not os.access(".", os.W_OK | os.X_OK, dir_fd=fd):
                return "not_writable"
        catch_all = taxonomy.catch_all(row.folder).rsplit("/", 1)[-1]
        key = self._make(parts, exist, dst_fd, catch_all)
        target = f"{folder}/{name}"
        entry = journal.record(
            "move",
            src=row.src,
            dst=target,
            dev=row.dev,
            ino=row.ino,
            kind=row.kind,
            size=row.size,
            mtime_ns=row.mtime_ns,
            whole=row.whole,
        )

        if self.held is None:
            journal.change(self.log, entry, None)
            self.below.move(row.src, target)
        else:
            judges = (self._passable(row.folder), self._destination)
            source = row.src, _key(os.fstat(src_fd))
            done = shift(self.log, entry, self.root_fd, row, source, (target, key), judges)
            # this also answers for a second name of the file: the rename set the shared ctime
            self.ours[row.dev, row.ino] = done.get("ctime_ns")
        self.moved += 1
        return ""

    def run_row(self, row: plan.Row) -> None:
        if self.held is not None:
            self.held.check()
        seen = None
        try:
            reason = self.row(row)
        except (fsguard.NotDurable, fsguard.NoReplaceUnsupported):
            raise
        except MovedBack as e:
            reason = e.reason
        except journal.Stranded as e:
            reason, seen = "stranded", e.now
        except journal.Unsettled:
            reason = "unsettled"
        except folders.FolderRefused:
            reason = "folder_refused"
        except fsguard.NameRefused:
            reason = "name_refused"
        except OSError as e:
            reason = reason_of(e)
        if reason:
            now = seen or journal.whereabouts(
                self.root_fd, row.src, None, row.dev, row.ino, view=self.below
            )
            if now is None and reason in journal.LOST:
                now = journal.find(self.root_fd, row.dev, row.ino)
            self.report.keep(row.src, reason, now)

    def _is_category(self, path: str) -> bool:
        base = taxonomy.load(self.run.root, self.run.effective)
        subs = runs.subcategories(self.run)
        catch_all = {names.key(taxonomy.catch_all(f).rsplit("/", 1)[-1]) for f in ("", "x")}
        return (
            names.key(path.rsplit("/", 1)[-1]) in catch_all
            or taxonomy.valid_target(path, base, subs) is not None
        )

    def prune(self) -> None:
        emptied = [e["src"] for e in journal.effects(self.log.entries) if e["op"] == "move"]
        opened = [
            key for key, answer in runs.entry_answers(self.run).items() if answer.action == "open"
        ]
        for src, dev, ino in sorted(opened, key=lambda k: (-k[0].count("/"), k[0])):
            if not any(s.startswith(src + "/") for s in emptied) or self._is_category(src):
                continue
            if self.held is not None:
                self.held.check()
            try:
                self._prune_one(src, (dev, ino))
            except fsguard.NotDurable:
                raise
            except FileNotFoundError:
                continue  # removed by an earlier call
            except (folders.FolderRefused, journal.Unsettled, OSError):
                now = journal.whereabouts(self.root_fd, src, None, dev, ino, replaced=True)
                self.report.keep(src, "folder_kept", now)

    def _prune_one(self, src: str, key: tuple[int, int]) -> None:
        with journal.parent(self.root_fd, src, self._passable("")) as (parent_fd, name):
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != key:
                return
            with child(parent_fd, name) as fd:
                there = self.below.listing(src) if self.held is None else None
                if not prune_eligible(parent_fd, fd, there=there):
                    self.report.keep(src, "folder_kept", src)
                    return
                remove_folder(self.log, "rmdir", parent_fd, fd, src, self.held)
        self.removed += 1
        self.below.remove(src)


def _mkdir(fd: int, name: str, catch_all: str) -> dict:
    dev, ino = fsguard.mkdir_one(fd, name, allow=(catch_all,))
    return {"dev": dev, "ino": ino}


def _identity(fd: int, name: str) -> dict:
    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    return {"dev": st.st_dev, "ino": st.st_ino}


def _probe(root_fd: int) -> None:
    """Refuse before the first change what cannot move without replacing."""
    try:
        supported = fsguard.noreplace_supported(root_fd)
    except OSError as e:
        if e.errno in (errno.ENOSPC, errno.EDQUOT):
            raise journal.Stopped("the disk is full; the command stopped") from e
        raise MoveError("the folder cannot be written to; nothing was moved") from e
    if not supported:
        raise fsguard.NoReplaceUnsupported


def _move_run(args: argparse.Namespace, run: runs.Run, root_fd: int) -> dict:
    held = args.lock
    if held is not None:
        _probe(root_fd)
    report = Report(args.view)
    log = journal.Journal(run, root_fd, write=held is not None)
    for entry in journal.settle(log):
        report.unsettled(root_fd, entry)
    already = sum(e["op"] == "move" for e in journal.effects(log.entries))
    move = _Move(run, root_fd, held, log, report)
    rows = [r for r in review.effective_rows(run) if plan.state(r, log.entries) != "moved"]
    for row in sorted(rows, key=lambda r: (r.level, r.n)):
        move.run_row(row)
    move.prune()
    return report.payload(
        run,
        held,
        moved=move.moved,
        already_done=already,
        folders_made=move.made,
        folders_removed=move.removed,
    )


def _move(args: argparse.Namespace) -> int:
    run = runs.load(data_root(), args.run)
    runs.use_view(args, run)
    check_target(args, run, args.lock)
    with plan.hold(run):
        root_fd = folders.open_root(run.target, run.key)
        try:
            payload = _move_run(args, run, root_fd)
        finally:
            os.close(root_fd)
    cli.emit(payload)
    return 0


def _sample(folder: Path) -> list[list[str]]:
    return [
        ["categories", "--init", "de"],
        ["start", str(folder), "--set", "young_seconds=0"],
        ["plan", "{run}"],
        *([["approve", "{run}"]] if sys.platform == "darwin" else []),
        ["move", str(folder), "--run", "{run}", "--confirm"],
    ]


def register(reg) -> None:
    p = reg.add(
        "move",
        mutating=True,
        help="move the approved entries (dry run without --confirm)",
        sample=_sample,
        shows_names=True,
    )
    p.add_argument("--run", required=True, metavar="RUN")
    p.set_defaults(func=_move)
