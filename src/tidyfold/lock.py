"""Folder lock (D12): one flock per target folder; ancestors and descendants conflict."""

import contextlib
import fcntl
import json
import os
import pwd
import re
import stat
import sys
from pathlib import Path, PurePosixPath
from typing import Self

from tidyfold import datafs, paths, strictjson

_NAME = re.compile(r"lock-(-?[0-9]+)-([0-9]+)")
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


@contextlib.contextmanager
def _owner_only():
    """Create things with no rights for group or others; the umask is put back afterwards."""
    old = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(old)


def _home() -> str:
    """The home folder from the user database; the one reader of it. `$HOME` is not read."""
    try:
        home = pwd.getpwuid(os.getuid()).pw_dir
    except KeyError:
        home = ""
    if not home or not os.path.isabs(home):
        raise LockError("no home folder")
    return home


def user_root() -> Path:
    """The per-user folder that holds the lock files; missing parts are created, mode 0700."""
    home = _home()
    if sys.platform == "darwin":
        parts = ("Library", "Application Support", "tidyfold")
    elif sys.platform.startswith("linux"):
        parts = (".local", "state", "tidyfold")
    else:
        raise LockError("unsupported platform")
    path = Path(home)
    with _owner_only():
        for part in parts:
            path = path / part
            try:
                os.mkdir(path, 0o700)
            except FileExistsError:
                pass
            except OSError as e:
                raise LockError(f"lock folder unusable: {path}: {e}") from e
    return path


_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def lock_dir(root: Path) -> Path:
    """The lock folder under root, created if missing; LockError if any part is unsafe."""
    path, fd = root, -1
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        for part in ("runs", "locks", "private"):
            path = path / part
            try:
                child = os.open(part, _DIR, dir_fd=fd)
            except FileNotFoundError:
                with _owner_only():
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                child = os.open(part, _DIR, dir_fd=fd)
            parent, fd = fd, child
            os.close(parent)
            if stat.S_IMODE(os.fstat(fd).st_mode) != 0o700:
                os.fchmod(fd, 0o700)
    except OSError as e:
        raise LockError(f"lock folder unusable: {path}: {e}") from e
    finally:
        if fd >= 0:
            os.close(fd)
    return root / LOCK_DIR


_FOLDER = os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_SEARCH", os.O_RDONLY)


def _close_all(fds: list[int]) -> None:
    for fd in reversed(fds):
        os.close(fd)


def _hold_folders(real: str, key: tuple[int, int]) -> list[int]:
    """Shared flock on every folder above real, exclusive flock on real; opened one by one, links refused."""
    fds: list[int] = []
    path = "/"
    try:
        fds.append(os.open("/", _FOLDER))
        for name in [p for p in real.split("/") if p]:
            fcntl.flock(fds[-1], fcntl.LOCK_SH | fcntl.LOCK_NB)
            path = os.path.join(path, name)
            fds.append(os.open(name, _FOLDER, dir_fd=fds[-1]))
        fcntl.flock(fds[-1], fcntl.LOCK_EX | fcntl.LOCK_NB)
        st = os.fstat(fds[-1])
        if (st.st_dev, st.st_ino) != key:
            raise LockError(f"target folder changed: {real}")
    except BlockingIOError:
        _close_all(fds)
        raise LockBusy(path) from None
    except OSError as e:
        _close_all(fds)
        raise LockError(f"cannot lock folder {path}: {e}") from e
    except BaseException:
        _close_all(fds)
        raise
    return fds


class Lock:
    def __init__(
        self,
        target: str,
        key: tuple[int, int],
        fd: int,
        folders: list[int],
        target_fd: int,
        root: Path,
        name: str,
    ) -> None:
        self.target = target
        self.key = key
        self._fd: int | None = fd
        self._folders = folders
        self._target_fd: int | None = target_fd
        self._root = root
        self._name = name

    def release(self) -> None:
        fd, self._fd = self._fd, None
        target_fd, self._target_fd = self._target_fd, None
        folders, self._folders = self._folders, []
        try:
            try:
                if fd is not None:
                    os.close(fd)
            finally:
                if target_fd is not None:
                    os.close(target_fd)
        finally:
            _close_all(folders)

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
        rec = strictjson.loads(data)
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
    """Take the lock of target: folder locks first, then the lock file.

    Limit: the folder locks hold only on this computer.
    """
    real, key = resolve(target)
    folders = _hold_folders(real, key)
    try:
        target_fd = _open_target(real, key)
    except BaseException:
        _close_all(folders)
        raise
    try:
        fd = _take_file(root, real, key)
    except BaseException:
        os.close(target_fd)
        _close_all(folders)
        raise
    return Lock(real, key, fd, folders, target_fd, root, lock_name(key).name)


def _open_target(real: str, key: tuple[int, int]) -> int:
    """The Lock's own fd on the target folder; LockError if it is no longer the locked one."""
    try:
        fd = os.open(real, _FOLDER)
    except OSError as e:
        raise LockError(f"cannot open target folder {real}: {e}") from e
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != key:
            raise LockError(f"target folder changed: {real}")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _take_file(root: Path, real: str, key: tuple[int, int]) -> int:
    rel = lock_name(key)
    lock_dir(root)
    try:
        with _owner_only():
            fd = datafs.open_fd(root, rel, create=True)
    except (ValueError, OSError) as e:
        raise LockError(f"lock file unusable: {root / rel}: {e}") from e
    try:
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
    try:
        record = json.dumps({"path": real, "pid": os.getpid()}).encode() + b"\n"
        os.ftruncate(fd, 0)
        os.pwrite(fd, record, 0)
        datafs.durable_fsync(fd)
        other = _scan(root, real, rel.name)
    except BaseException:
        os.close(fd)
        raise
    if other is not None:
        os.close(fd)
        raise LockBusy(other)
    return fd
