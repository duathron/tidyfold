"""Folder lock (D12): one flock per target folder; ancestors and descendants conflict."""

import fcntl
import json
import os
import re
import stat
from pathlib import Path, PurePosixPath
from typing import Self

from tidyfold import datafs, paths

_NAME = re.compile(r"lock-([0-9]+)-([0-9]+)")
_MAX_RECORD = 65536
LOCK_DIR = PurePosixPath("runs/locks/private")


class BadTarget(Exception):
    pass


class LockError(Exception):
    """The own lock file is unusable."""


class LockBusy(Exception):
    def __init__(self, other: str) -> None:
        super().__init__(other)
        self.other = other


def resolve(target: Path) -> tuple[str, tuple[int, int]]:
    try:
        real = os.path.realpath(target, strict=True)
        st = os.stat(real)
    except OSError as e:
        raise BadTarget(f"cannot use target folder {target}: {e}") from e
    if not stat.S_ISDIR(st.st_mode):
        raise BadTarget(f"target is not a folder: {target}")
    return real, (st.st_dev, st.st_ino)


def lock_name(key: tuple[int, int]) -> PurePosixPath:
    return LOCK_DIR / f"lock-{key[0]}-{key[1]}"


def lock_dir(root: Path) -> Path:
    """The lock folder under root, created if missing; LockError if any part is unsafe."""
    path = root
    try:
        for part in ("runs", "locks", "private"):
            path = path / part
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                try:
                    os.mkdir(path, 0o700)
                except FileExistsError:
                    pass
                st = os.lstat(path)
            if not stat.S_ISDIR(st.st_mode):
                raise LockError(f"lock folder unusable: {path}")
            if stat.S_IMODE(st.st_mode) != 0o700:
                os.chmod(path, 0o700)
    except OSError as e:
        raise LockError(f"lock folder unusable: {path}: {e}") from e
    return path


class Lock:
    def __init__(self, target: str, key: tuple[int, int], fd: int) -> None:
        self.target = target
        self.key = key
        self._fd: int | None = fd

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is not None:
            os.close(fd)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.release()


def _record_path(fd: int, hkey: tuple[int, int]) -> str | None:
    """The holder's recorded folder, only if the record is valid and matches hkey."""
    try:
        data = os.pread(fd, _MAX_RECORD + 1, 0)
        if len(data) > _MAX_RECORD:
            return None
        rec = json.loads(data.decode("utf-8"))
        if not isinstance(rec, dict):
            return None
        path = rec.get("path")
        if type(path) is not str:
            return None
        st = os.stat(path)
        if (st.st_dev, st.st_ino) != hkey:
            return None
        return path
    except (OSError, ValueError, RecursionError):
        return None


def _inside_holder(real: str, hkey: tuple[int, int]) -> bool:
    cur = real
    while True:
        st = os.stat(cur)
        if (st.st_dev, st.st_ino) == hkey:
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def _scan(root: Path, real: str, own_name: str) -> str | None:
    """Return the conflicting holder's description, or None."""
    for name in os.listdir(root / LOCK_DIR):
        m = _NAME.fullmatch(name)
        if m is None or name == own_name:
            continue
        unknown = f"unknown ({name})"
        try:
            fd = datafs.open_fd(root, LOCK_DIR / name, create=False)
        except FileNotFoundError:
            continue
        except (ValueError, OSError):
            return unknown
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                continue
            except BlockingIOError:
                pass
            hkey = (int(m.group(1)), int(m.group(2)))
            path = _record_path(fd, hkey)
            try:
                inside = _inside_holder(real, hkey)
            except OSError:
                return unknown
            if inside:
                return path or unknown
            if path is None:
                return unknown
            try:
                if paths.is_within(Path(path), Path(real)):
                    return path
            except OSError:
                return unknown
        finally:
            os.close(fd)
    return None


def acquire(root: Path, target: Path) -> Lock:
    """Take the lock of target.

    Limit: if a held lock file, or any folder it is in, is moved or deleted, a second run
    can take the same folder or one above or below it.
    """
    real, key = resolve(target)
    rel = lock_name(key)
    lock_dir(root)
    try:
        fd = datafs.open_fd(root, rel, create=True)
    except (ValueError, OSError) as e:
        raise LockError(f"lock file unusable: {root / rel}: {e}") from e
    try:
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        try:
            other = _record_path(fd, key) or f"unknown ({rel.name})"
        finally:
            os.close(fd)
        raise LockBusy(other) from None
    except BaseException:
        os.close(fd)
        raise
    try:
        st = os.fstat(fd)
        try:
            seen = os.lstat(root / rel)
        except FileNotFoundError:
            seen = None
        if seen is None or (seen.st_dev, seen.st_ino) != (st.st_dev, st.st_ino):
            raise LockBusy(f"unknown ({rel.name})")
    except BaseException:
        os.close(fd)
        raise
    lk = Lock(real, key, fd)
    try:
        record = json.dumps({"path": real, "pid": os.getpid()}).encode() + b"\n"
        os.ftruncate(fd, 0)
        os.pwrite(fd, record, 0)
        datafs.durable_fsync(fd)
        other = _scan(root, real, rel.name)
    except BaseException:
        lk.release()
        raise
    if other is not None:
        lk.release()
        raise LockBusy(other)
    return lk
