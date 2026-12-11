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

from tidyfold import datafs, strictjson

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
    try:
        st = os.lstat(path)
    except OSError as e:
        raise LockError(f"lock folder unusable: {path}: {e}") from e
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise LockError(f"lock folder unusable: {path}: not a folder of this user")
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

    def check(self) -> None:
        """Decide overlap again, from the folders held now (A15a: before every move).

        LockError if the own lock file is lost; LockBusy on overlap or an unknown holder.
        It writes nothing.
        """
        if self._fd is None or self._target_fd is None:
            raise LockError("lock already released")
        try:
            seen = os.lstat(self._root / LOCK_DIR / self._name)
            own = os.fstat(self._fd)
        except OSError:
            raise LockError("own lock file lost") from None
        if (seen.st_dev, seen.st_ino) != (own.st_dev, own.st_ino) or own.st_nlink != 1:
            raise LockError("own lock file lost")
        other = _scan(self._root, self._name, self._target_fd)
        if other is not None:
            raise LockBusy(other)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc) -> None:
        self.release()


class _Unverifiable(Exception):
    """A foreign run cannot be judged; the caller treats it as unknown."""


_MAX_DEPTH = 4096


def _read_record(fd: int) -> dict[str, int] | None:
    """The holder's record `{pid, fd}`; None unless both are exact non-negative ints."""
    try:
        data = os.pread(fd, _MAX_RECORD + 1, 0)
        if len(data) > _MAX_RECORD:
            return None
        rec = strictjson.loads(data)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(rec, dict):
        return None
    pid, held_fd = rec.get("pid"), rec.get("fd")
    if type(pid) is not int or type(held_fd) is not int or pid < 0 or held_fd < 0:
        return None
    return {"pid": pid, "fd": held_fd}


def _holder_path(name: str, rec: dict[str, int]) -> str:
    m = _NAME.fullmatch(name)
    if m is None:
        raise _Unverifiable(name)
    if sys.platform == "darwin":
        return f"/.vol/{m.group(1)}/{m.group(2)}"
    return f"/proc/{rec['pid']}/fd/{rec['fd']}"


def _holder_folder(name: str, rec: dict[str, int]) -> int:
    """An fd on the holder's folder; raises OSError or ValueError if it cannot be verified.

    Linux opens `/proc/<pid>/fd/<fd>`, a magic link, so there is no O_NOFOLLOW there.
    """
    m = _NAME.fullmatch(name)
    if m is None:
        raise _Unverifiable(name)
    flags = _FOLDER if sys.platform == "darwin" else os.O_RDONLY | os.O_DIRECTORY
    fd = os.open(_holder_path(name, rec), flags)
    try:
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) != (int(m.group(1)), int(m.group(2))):
            raise ValueError("key mismatch")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _walk(fd: int) -> list[tuple[int, int]]:
    """The (dev, ino) of the folder on fd and of every folder above it, up to the root."""
    cur = os.dup(fd)
    try:
        st = os.fstat(cur)
        chain = [(st.st_dev, st.st_ino)]
        while True:
            if len(chain) > _MAX_DEPTH:
                raise _Unverifiable("chain too deep")
            parent = os.open("..", _FOLDER, dir_fd=cur)
            os.close(cur)
            cur = parent
            st = os.fstat(cur)
            if (st.st_dev, st.st_ino) == chain[-1]:
                return chain
            chain.append((st.st_dev, st.st_ino))
    finally:
        os.close(cur)


def _chain(fd: int) -> list[tuple[int, int]]:
    """The chain, walked again until two walks in a row agree; unknown after three."""
    previous = None
    for _ in range(3):
        current = _walk(fd)
        if current == previous:
            return current
        previous = current
    raise _Unverifiable("chain keeps changing")


def _current_path(fd: int) -> str:
    if sys.platform == "darwin":
        raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
        return os.fsdecode(raw.split(b"\0", 1)[0])
    return os.readlink(f"/proc/self/fd/{fd}")


def _place(fd: int, name: str) -> str:
    """Where the holder's folder is now, for the message; `unknown (<name>)` if not readable."""
    try:
        path = _current_path(fd)
    except (OSError, ValueError):
        return f"unknown ({name})"
    return path if path.startswith("/") else f"unknown ({name})"


def _holder_place(fd: int, name: str) -> str:
    """The place of the holder of the lock file on fd (same key as ours), or unknown."""
    rec = _read_record(fd)
    if rec is not None:
        try:
            hfd = _holder_folder(name, rec)
        except (OSError, ValueError, _Unverifiable):
            pass
        else:
            try:
                return _place(hfd, name)
            finally:
                os.close(hfd)
    return f"unknown ({name})"


def _released(fd: int) -> bool:
    """True if the lock on fd can be taken now: its holder is gone."""
    try:
        # SH, not EX: a shared holder elsewhere is a holder too; we only ask "is anyone holding it"
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _scan(root: Path, own_name: str, own_fd: int) -> str | None:
    """Return the conflicting holder's place or `unknown (<name>)`, or None.

    Two runs overlap if my folder is in the holder's chain or the holder's folder is in mine
    (never both full chains: they share `/`).
    """
    mine: list[tuple[int, int]] | None = None
    try:
        names = os.listdir(root / LOCK_DIR)
    except OSError as e:
        raise LockError(f"lock folder unusable: {root / LOCK_DIR}: {e}") from e
    for name in names:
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
            hfd = -1
            try:
                try:
                    rec = _read_record(fd)
                    if rec is None:
                        raise _Unverifiable(name)
                    hfd = _holder_folder(name, rec)
                    if mine is None:
                        mine = _chain(own_fd)
                    theirs = _chain(hfd)
                except (OSError, ValueError, _Unverifiable):
                    if _released(fd):
                        continue
                    return unknown
                if mine[0] in theirs or hkey in mine:
                    return _place(hfd, name)
            finally:
                if hfd >= 0:
                    os.close(hfd)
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
        fd = _take_file(root, key, target_fd)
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


def _take_file(root: Path, key: tuple[int, int], target_fd: int) -> int:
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
            other = _holder_place(fd, rel.name)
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
        record = json.dumps({"pid": os.getpid(), "fd": target_fd}).encode() + b"\n"
        os.ftruncate(fd, 0)
        os.pwrite(fd, record, 0)
        datafs.durable_fsync(fd)
        other = _scan(root, rel.name, target_fd)
    except BaseException:
        os.close(fd)
        raise
    if other is not None:
        os.close(fd)
        raise LockBusy(other)
    return fd
