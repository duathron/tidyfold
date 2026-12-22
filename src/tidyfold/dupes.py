"""Files with identical content below a folder (A7). Nothing in the folder is changed.

The walk goes down by folder fd only and judges every entry with `protect.protection`: only
FREE, local folders are entered and only FREE, local regular files with content are candidates.
Size first, then SHA-256, and only where at least two different files (dev, ino) share a size:
two names of one file are one file. A file that is not the one the walk saw, before or after
reading or just before the report, is "not checkable", never a match.

Digests are kept per (dev, ino, size, mtime_ns, ctime_ns) in a ledger without paths, so a stopped
run continues. They only preselect: on exFAT all five stay equal when a file is written in place
and its mtime put back. So every member of a preselected group is read and hashed again, and only
these digests make a group. One ledger line holds a batch: a line per file would cost one full sync
each.
"""

import argparse
import contextlib
import datetime
import errno
import fcntl
import hashlib
import os
import re
import stat
import time
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from tidyfold import cli, config, datafs, folders, icloud, ledger, paths, protect, view

_BLOCK = 1 << 20
_MAX_DEPTH = 100
"""Levels of folders below the target that are entered; every one is opened from the target."""
_FLUSH_ROWS = 200
_FLUSH_SECONDS = 5.0
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC

Ident = tuple[int, int, int, int, int]
"""(dev, ino, size, mtime_ns, ctime_ns). ctime too: a program can put mtime back after writing."""


class DuplicatesError(view.UserError):
    private_text = "duplicates could not be checked"


class _Busy(DuplicatesError):
    private_text = "duplicates is already running for this folder"


class _BadData(DuplicatesError):
    private_text = "tidyfold's data folder cannot be used"


@dataclass(frozen=True)
class File:
    parent: str
    parent_key: tuple[int, int]
    name: str
    ident: Ident

    @property
    def rel(self) -> str:
        return f"{self.parent}/{self.name}" if self.parent else self.name


@dataclass
class Found:
    groups: list[list[File]]
    skipped: Counter[str]
    not_checkable: list[tuple[str, str]]


def _ident(st: os.stat_result) -> Ident:
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _open_folder(root_fd: int, rel: str, key: tuple[int, int]) -> int:
    """Open `rel`; it must still be the local folder that was judged."""
    fd = folders.dir_chain(root_fd, rel)
    st = os.fstat(fd)
    if (st.st_dev, st.st_ino) != key or icloud.of_stat(st).cloud:
        os.close(fd)
        raise folders.FolderRefused
    return fd


def _walk(root_fd: int, effective: config.Effective, now: float, found: Found) -> list[File]:
    """The candidates below `root_fd`. One folder is open at a time, however deep the tree."""
    root = os.fstat(root_fd)
    files: list[File] = []
    todo = [("", (root.st_dev, root.st_ino))]
    while todo:
        rel, key = todo.pop()
        try:
            fd = _open_folder(root_fd, rel, key)
        except (OSError, folders.FolderRefused):
            found.not_checkable.append((rel, "changed"))
            continue
        try:
            try:
                listed = os.listdir(fd)
            except OSError:
                found.skipped["unreadable"] += 1
                continue
            for name in listed:
                below = f"{rel}/{name}" if rel else name
                try:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except OSError:
                    found.not_checkable.append((below, "changed"))
                    continue
                verdict = protect.protection(
                    fd,
                    name,
                    st,
                    root_dev=root.st_dev,
                    extra=effective.values["protect_extra"],
                    young_seconds=effective.values["young_seconds"],
                    now=now,
                )
                if verdict.klass is not protect.Klass.FREE:
                    found.skipped[verdict.reason] += 1
                elif icloud.of_stat(st).cloud:
                    found.skipped["cloud"] += 1
                elif stat.S_ISDIR(st.st_mode) and below.count("/") >= _MAX_DEPTH:
                    found.skipped["too_deep"] += 1
                elif stat.S_ISDIR(st.st_mode):
                    todo.append((below, (st.st_dev, st.st_ino)))
                elif st.st_size == 0:
                    found.skipped["empty"] += 1
                else:
                    files.append(File(rel, key, name, _ident(st)))
        finally:
            os.close(fd)
    return files


def _by_folder(root_fd: int, files: list[File], found: Found) -> Iterator[tuple[int, File]]:
    """Each file with the fd of its folder; files of a changed folder are not checkable."""
    held, fd = None, -1
    try:
        for file in sorted(files, key=lambda f: (f.parent, f.name)):
            if file.parent != held:
                if fd >= 0:
                    os.close(fd)
                held, fd = file.parent, -1
                with contextlib.suppress(OSError, folders.FolderRefused):
                    fd = _open_folder(root_fd, file.parent, file.parent_key)
            if fd < 0:
                found.not_checkable.append((file.rel, "changed"))
            else:
                yield fd, file
    finally:
        if fd >= 0:
            os.close(fd)


def _digest(dir_fd: int, name: str, ident: Ident) -> str | None:
    """SHA-256 of the file `ident` describes; None if it is another one before or after."""
    fd = os.open(name, _FILE_FLAGS, dir_fd=dir_fd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or _ident(st) != ident or icloud.of_stat(st).cloud:
            return None
        digest = hashlib.sha256()
        read = 0
        while read <= ident[2] and (block := os.read(fd, _BLOCK)):
            digest.update(block)
            read += len(block)
        if read != ident[2] or _ident(os.fstat(fd)) != ident:
            return None
        return digest.hexdigest()
    finally:
        os.close(fd)


def _still(dir_fd: int, file: File) -> bool:
    """The check just before the report: the name (lstat) still is the local file hashed."""
    try:
        st = os.stat(file.name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return False
    return _ident(st) == file.ident and not icloud.of_stat(st).cloud


class Cache:
    """The digests of the ledger; new ones are appended in batches."""

    def __init__(self, book: ledger.Ledger) -> None:
        self._book = book
        self._pending: list[list] = []
        self._since = time.monotonic()
        self.known: dict[Ident, str] = {}
        for entry in book.entries:
            rows = entry.get("rows")
            for row in rows if isinstance(rows, list) else []:
                if (
                    isinstance(row, list)
                    and len(row) == 6
                    and all(type(n) is int for n in row[:5])
                    and isinstance(row[5], str)
                    and _DIGEST_RE.fullmatch(row[5])
                ):
                    self.known[(row[0], row[1], row[2], row[3], row[4])] = row[5]

    def add(self, ident: Ident, digest: str) -> None:
        self.known[ident] = digest
        self._pending.append([*ident, digest])
        if len(self._pending) >= _FLUSH_ROWS or time.monotonic() - self._since >= _FLUSH_SECONDS:
            self.flush()

    def flush(self) -> None:
        if self._pending:
            rows, self._pending = self._pending, []
            self._book.append({"rows": rows})
        self._since = time.monotonic()


def _read(
    root_fd: int,
    files: list[File],
    digests: dict[Ident, str],
    failed: dict[Ident, str],
    cache: Cache,
    found: Found,
) -> None:
    """Hash each of `files` that is in neither dict; what is new also goes to the cache."""
    for fd, file in _by_folder(root_fd, files, found):
        if file.ident in digests or file.ident in failed:
            continue
        try:
            digest = _digest(fd, file.name, file.ident)
        except OSError as e:
            gone = e.errno in (errno.ENOENT, errno.ELOOP)
            failed[file.ident] = "changed" if gone else "unreadable"
            continue
        if digest is None:
            failed[file.ident] = "changed"
            continue
        digests[file.ident] = digest
        if cache.known.get(file.ident) != digest:
            cache.add(file.ident, digest)


def _matching(files: list[File], digests: dict[Ident, str]) -> list[list[File]]:
    """Files of one digest, where they are at least two different files."""
    same: dict[str, list[File]] = {}
    for file in files:
        if file.ident in digests:
            same.setdefault(digests[file.ident], []).append(file)
    return [group for group in same.values() if len({f.ident[:2] for f in group}) > 1]


def groups(root_fd: int, effective: config.Effective, *, now: float, cache: Cache) -> Found:
    """The groups of identical files below the open folder `root_fd`."""
    found = Found([], Counter(), [])
    by_size: dict[int, list[File]] = {}
    for file in _walk(root_fd, effective, now, found):
        by_size.setdefault(file.ident[2], []).append(file)
    candidates = [
        f for same in by_size.values() if len({f.ident[:2] for f in same}) > 1 for f in same
    ]

    failed: dict[Ident, str] = {}
    preselected = dict(cache.known)
    fresh: dict[Ident, str] = {}
    try:
        _read(root_fd, candidates, preselected, failed, cache, found)
        members = [f for same in _matching(candidates, preselected) for f in same]
        _read(root_fd, members, fresh, failed, cache, found)
    finally:
        cache.flush()
    found.not_checkable += [(f.rel, failed[f.ident]) for f in candidates if f.ident in failed]

    for same in _matching(members, fresh):
        checked = []
        for fd, file in _by_folder(root_fd, same, found):
            if _still(fd, file):
                checked.append(file)
            else:
                found.not_checkable.append((file.rel, "changed"))
        if len({f.ident[:2] for f in checked}) > 1:
            found.groups.append(checked)
    return found


def _private_folder(root: Path, run_rel: PurePosixPath) -> None:
    for rel in (run_rel, run_rel / "private"):
        try:
            os.mkdir(root / rel, 0o700)
        except FileExistsError:
            if not stat.S_ISDIR(os.lstat(root / rel).st_mode):
                raise _BadData(_BadData.private_text) from None


@contextlib.contextmanager
def _alone(root: Path, rel: PurePosixPath) -> Iterator[None]:
    """One run per target folder at a time: two would damage each other's ledger."""
    fd = datafs.open_fd(root, rel, create=True)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise _Busy(_Busy.private_text) from None
        yield
    finally:
        os.close(fd)


def _open_ledger(root: Path, rel: PurePosixPath, binding: str) -> ledger.Ledger:
    """The ledger is only a cache: a damaged one is set aside and built again."""
    try:
        return ledger.open(root, rel, binding)
    except ledger.LedgerError:
        datafs.move_aside(root, rel, "damaged")
        return ledger.open(root, rel, binding)


def _report(found: Found, shown) -> dict:
    out = []
    for files in found.groups:
        names: dict[tuple[int, int], list[str]] = {}
        for file in files:
            names.setdefault(file.ident[:2], []).append(shown(file.rel))
        out.append(
            {
                "size": files[0].ident[2],
                "count": len(files),
                "files": len(names),
                "members": sorted(n for same in names.values() for n in same),
                "same_file": sorted(sorted(same) for same in names.values() if len(same) > 1),
                "further_copy_bytes": files[0].ident[2] * (len(names) - 1),
            }
        )
    out.sort(key=lambda g: (-g["further_copy_bytes"], g["members"]))
    # a file of a changed folder is met once per pass: listed once
    not_checkable = [
        {"path": shown(rel), "reason": why} for rel, why in dict(found.not_checkable).items()
    ]
    return {
        "groups": out,
        "totals": {
            "groups": len(out),
            "members": sum(g["count"] for g in out),
            "further_copies": sum(g["files"] - 1 for g in out),
            "further_copy_bytes": sum(g["further_copy_bytes"] for g in out),
        },
        "skipped": dict(found.skipped),
        "not_checkable": sorted(not_checkable, key=lambda e: e["path"]),
    }


def _run(args: argparse.Namespace) -> int:
    overrides = {} if args.young_seconds is None else {"young_seconds": args.young_seconds}
    try:
        data_root = paths.data_root(os.environ, cli.CODE_ROOT, Path.home())
    except paths.UnsafeDataRoot as e:
        raise _BadData(_BadData.private_text) from e
    # before anything is written: a refused folder stays untouched
    effective = config.load(data_root, overrides)
    real, key = protect.root_ok(
        args.target,
        data_root=data_root,
        code_root=cli.CODE_ROOT,
        home=Path.home(),
        env=os.environ,
        extra=effective.values["protect_extra"],
    )
    try:
        root = cli.data_dir()
        run_rel = PurePosixPath("runs", f"duplicates-{key[0]}-{key[1]}")
        _private_folder(root, run_rel)
        with _alone(root, run_rel / "private" / "lock"):
            private = args.view.private
            if private:
                view.init_store(root, run_rel)
                args.view = view.View(private=True, store=(root, run_rel))
            binding = ledger.binding(effective, f"duplicates:{key[0]}-{key[1]}")
            book = _open_ledger(root, run_rel / "private" / "hashes.jsonl", binding)
            root_fd = folders.open_root(real, key)
            try:
                found = groups(root_fd, effective, now=time.time(), cache=Cache(book))
            finally:
                os.close(root_fd)
            payload = _report(found, args.view.for_claude)
            payload["checked_at"] = datetime.datetime.now(datetime.UTC).isoformat(
                timespec="seconds"
            )
            args.view.save()  # under the lock, and before any placeholder is shown
    except (OSError, paths.UnsafeDataRoot, ledger.LedgerError) as e:
        raise _BadData(_BadData.private_text) from e
    cli.emit(payload)
    return 0


def register(reg) -> None:
    p = reg.add(
        "duplicates",
        mutating=False,
        help="list files with identical content (read-only)",
        # fresh sample files are younger than the default, which would leave nothing to show
        sample=lambda d: [["duplicates", str(d), "--young-seconds", "0"]],
        shows_names=True,
    )
    p.add_argument("target")
    p.add_argument("--young-seconds", type=int, help="skip files changed more recently than this")
    p.set_defaults(func=_run)
