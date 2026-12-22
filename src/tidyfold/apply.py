"""The `move` command (A15a) and the removal of emptied folders (A15b).

Per row, in this order: the lock is still ours, the row is approved as it is now, the entry is the
planned one (`plan.same_identity`), `protect` allows it, `collision` allows the destination, both
folders are reached by `folders.dir_chain`, then `intent`, `move_noreplace`, `done`. One row that
cannot move never stops the others; a lost lock, the journal, a full disk or a change that could
not be made durable stop the command. Every check that needs no write runs before a category
folder is made. The dry run does the same and writes nothing.

At the end the folders the user opened and tidyfold moved something out of are removed if
`prune_eligible` says so, deepest first.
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
    parent_fd: int, fd: int, *, gone: Collection[str] = (), restore: bool = True
) -> bool:
    """May the open folder `fd` be removed? The only decision for that; anything unclear is no.

    It must belong to the user, hold nothing but a `.DS_Store` file (names in `gone` count as
    not there: the dry run) and carry no attribute, access list or flag of its own. With
    `restore` it must also be one that `restore_dir` brings back as it was: no setuid, setgid or
    sticky bit and the group a new folder gets there. A folder tidyfold made needs no restore.
    """
    try:
        st = os.fstat(fd)
        if st.st_uid != os.geteuid():
            return False
        rest = set(journal.listing(fd)) - set(gone)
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

    def keep(self, path: str, reason: str) -> None:
        self.reasons[reason] += 1
        if len(self.left) < _LEFT_CAP:
            self.left.append({"name": self._view.for_claude(path), "reason": reason})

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
        self.moved = self.made = self.removed = 0
        # dry run only: what would have changed, by folder
        self.gone: dict[str, set[str]] = {}
        self.arrived: dict[str, set[str]] = {}
        self.virtual: set[str] = set()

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
        """(parts in the spelling on disk, how many of them exist, fd of the deepest one)."""
        parts = dst.split("/")
        fd = os.dup(self.root_fd)
        try:
            for at, part in enumerate(parts):
                found = journal.listing(fd)
                if part not in found:
                    same = [n for n in found if names.key(n) == names.key(part)]
                    if not same:
                        return parts, at, fd
                    if len(same) > 1:
                        raise NotADirectoryError(errno.ENOTDIR, "ambiguous")
                    parts[at] = same[0]
                st = os.stat(parts[at], dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISDIR(st.st_mode):
                    raise NotADirectoryError(errno.ENOTDIR, "not a folder")
                if self._judge(fd, parts[at], st, True, 0).klass != protect.Klass.FREE:
                    raise folders.FolderRefused
                below = folders.dir_chain(fd, parts[at])
                os.close(fd)
                fd = below
        except BaseException:
            os.close(fd)
            raise
        return parts, len(parts), fd

    def _make(self, parts: list[str], exist: int, fd: int, catch_all: str) -> None:
        """Make the missing part of the destination; `fd` is the deepest existing folder."""
        opened = []
        try:
            for at in range(exist, len(parts)):
                name, path = parts[at], "/".join(parts[: at + 1])
                if path in self.virtual:
                    continue
                entry = journal.record("mkdir", dst=path)
                made = journal.change(
                    self.log,
                    entry,
                    self.held and (lambda fd=fd, name=name: _mkdir(fd, name, catch_all)),
                    after=lambda fd=fd, name=name: _identity(fd, name),
                )
                self.made += 1
                if self.held is None:
                    self.virtual.add(path)
                    continue
                fd = os.open(name, _DIR, dir_fd=fd)
                opened.append(fd)
                st = os.fstat(fd)
                if (st.st_dev, st.st_ino) != (made["dev"], made["ino"]):
                    raise folders.FolderRefused
        finally:
            for each in opened:
                os.close(each)

    def row(self, row: plan.Row) -> str:
        """Move one row; "" or the reason why it stays."""
        if not review.movable(row):
            return "skipped" if row.how == "skip" else "no_destination"
        if not approve.ready(self.run, row):
            return "not_approved"
        above = row.src.rpartition("/")[0]
        with journal.parent(self.root_fd, row.src, self._passable(row.folder)) as (src_fd, name):
            st = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
            if not plan.same_identity(row, st):
                return "changed"
            values = self.run.effective.values
            verdict = self._judge(src_fd, name, st, False, values["young_seconds"])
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
                return self._into(row, st, src_fd, name, above, parts, exist, dst_fd)
            finally:
                os.close(dst_fd)

    def _into(self, row, st, src_fd, name, above, parts, exist, dst_fd) -> str:
        folder = "/".join(parts)
        there = journal.listing(dst_fd) if exist == len(parts) else []
        found = collision.resolve(row, [*there, *self.arrived.get(folder, ())], ())
        if found != "ok":
            return found
        for fd in (src_fd, dst_fd):
            if not os.access(".", os.W_OK | os.X_OK, dir_fd=fd):
                return "not_writable"
        catch_all = taxonomy.catch_all(row.folder).rsplit("/", 1)[-1]
        self._make(parts, exist, dst_fd, catch_all)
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

        def act() -> dict:
            return _identity_of(fsguard.move_noreplace(src_fd, name, end_fd, name))

        def after() -> dict:
            st = journal.lookup(self.root_fd, target)
            return _identity_of(st) if st is not None else {}

        # opened before the intent: nothing that can fail lies between the move and its line
        end_fd = folders.dir_chain(self.root_fd, folder) if self.held is not None else -1
        try:
            done = journal.change(self.log, entry, self.held and act, after=after)
        finally:
            if end_fd >= 0:
                os.close(end_fd)
        if self.held is None:
            self.gone.setdefault(above, set()).add(name)
            self.arrived.setdefault(folder, set()).add(name)
        elif any(done[k] != entry[k] for k in ("dev", "ino", "kind")) or (
            row.kind != "dir" and (done["size"], done["mtime_ns"]) != (row.size, row.mtime_ns)
        ):
            return "swapped"  # journalled with what was really moved, so undo brings it back
        self.moved += 1
        return ""

    def run_row(self, row: plan.Row) -> None:
        if self.held is not None:
            self.held.check()
        try:
            reason = self.row(row)
        except (fsguard.NotDurable, fsguard.NoReplaceUnsupported):
            raise
        except folders.FolderRefused:
            reason = "folder_refused"
        except fsguard.NameRefused:
            reason = "name_refused"
        except OSError as e:
            reason = reason_of(e)
        if reason:
            self.report.keep(row.src, reason)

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
            except folders.FolderRefused:
                self.report.keep(src, "folder_kept")
            except OSError:
                self.report.keep(src, "folder_kept")

    def _prune_one(self, src: str, key: tuple[int, int]) -> None:
        above = src.rpartition("/")[0]
        with journal.parent(self.root_fd, src, self._passable("")) as (parent_fd, name):
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != key:
                return
            with child(parent_fd, name) as fd:
                if not prune_eligible(parent_fd, fd, gone=self.gone.get(src, ())):
                    self.report.keep(src, "folder_kept")
                    return
                remove_folder(self.log, "rmdir", parent_fd, fd, src, self.held)
        self.removed += 1
        if self.held is None:
            self.gone.setdefault(above, set()).add(name)


def _mkdir(fd: int, name: str, catch_all: str) -> dict:
    dev, ino = fsguard.mkdir_one(fd, name, allow=(catch_all,))
    return {"dev": dev, "ino": ino}


def _identity(fd: int, name: str) -> dict:
    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    return {"dev": st.st_dev, "ino": st.st_ino}


def _identity_of(st: os.stat_result) -> dict:
    """The identity fields of a journal line for what `st` describes."""
    kinds = {stat.S_IFREG: "file", stat.S_IFDIR: "dir", stat.S_IFLNK: "link"}
    return {
        "dev": st.st_dev,
        "ino": st.st_ino,
        "kind": kinds.get(stat.S_IFMT(st.st_mode), "other"),
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
    }


def _move_run(args: argparse.Namespace, run: runs.Run, root_fd: int) -> dict:
    held = args.lock
    if held is not None and not fsguard.noreplace_supported(root_fd):
        raise fsguard.NoReplaceUnsupported
    report = Report(args.view)
    log = journal.Journal(run, root_fd, write=held is not None)
    for entry in journal.settle(log):
        report.keep(entry["src"] or entry["dst"], "unsettled")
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
