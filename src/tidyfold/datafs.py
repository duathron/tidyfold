"""The only writer primitives for the data directory (D49/D50)."""

import contextlib
import errno
import fcntl
import os
import stat
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import NamedTuple


class IdentityChanged(ValueError):
    pass


class HardLinked(ValueError):
    pass


class Written(NamedTuple):
    path: Path
    identity: tuple[int, int]


def durable_fsync(fd: int) -> None:
    if hasattr(fcntl, "F_FULLFSYNC"):
        fcntl.fcntl(fd, fcntl.F_FULLFSYNC)
    else:
        os.fsync(fd)


def _walk(root: Path, rel: PurePosixPath, missing_ok: bool) -> tuple[Path, Path] | None:
    """Validate rel; every parent component must be a real directory.

    Returns (parent, path); with missing_ok a missing parent component yields None."""
    if rel.is_absolute() or ".." in rel.parts or len(rel.parts) < 2:
        raise ValueError(f"bad relative path: {rel}")
    if rel.parts[0] not in ("data", "runs"):
        raise ValueError(f"path must be under data/ or runs/: {rel}")
    cur = root
    for part in rel.parent.parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            if missing_ok:
                return None
            raise ValueError(f"cannot stat {cur}: not found") from None
        except OSError as e:
            raise ValueError(f"cannot stat {cur}: {e}") from e
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"not a real directory: {cur}")
    return cur, cur / rel.name


def _checked(root: Path, rel: PurePosixPath) -> tuple[Path, Path]:
    walked = _walk(root, rel, missing_ok=False)
    assert walked is not None
    return walked


def atomic_write(root: Path, rel: PurePosixPath, data: bytes) -> Written:
    parent, path = _checked(root, rel)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"not a regular file: {path}")
    fd, tmp = tempfile.mkstemp(dir=parent)
    try:
        try:
            with os.fdopen(fd, "wb", closefd=False) as f:
                f.write(data)
                f.flush()
            durable_fsync(fd)
            tst = os.fstat(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
        dfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            durable_fsync(dfd)
        finally:
            os.close(dfd)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        raise
    return Written(path, (tst.st_dev, tst.st_ino))


def create_new(root: Path, rel: PurePosixPath, data: bytes) -> Written:
    """Like `atomic_write`, but never replaces: FileExistsError if anything has the name.

    The last step is `os.link`, which refuses an existing name (a dangling link too).
    """
    parent, path = _checked(root, rel)
    fd, tmp = tempfile.mkstemp(dir=parent)
    try:
        try:
            with os.fdopen(fd, "wb", closefd=False) as f:
                f.write(data)
                f.flush()
            durable_fsync(fd)
            tst = os.fstat(fd)
        finally:
            os.close(fd)
        os.link(tmp, path)
    finally:
        os.unlink(tmp)
    dfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        durable_fsync(dfd)
    finally:
        os.close(dfd)
    return Written(path, (tst.st_dev, tst.st_ino))


def move_aside(root: Path, rel: PurePosixPath, suffix: str) -> Path:
    _parent, path = _checked(root, rel)
    try:
        st = os.lstat(path)
    except OSError as e:
        raise ValueError(f"cannot stat {path}: {e}") from e
    if not stat.S_ISREG(st.st_mode):
        raise ValueError(f"not a regular file: {path}")
    new = path.with_name(f"{path.name}.{suffix}.{time.time_ns()}.{os.getpid()}")
    os.link(path, new)
    os.unlink(path)
    return new


def _open_regular(path: Path, flags: int) -> tuple[int, os.stat_result]:
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENXIO, errno.EISDIR):
            raise ValueError(f"not a regular file: {path}") from e
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"not a regular file: {path}")
    except BaseException:
        os.close(fd)
        raise
    return fd, st


def append(
    root: Path, rel: PurePosixPath, data: bytes, expect: tuple[int, int] | None = None
) -> tuple[int, int]:
    _parent, path = _checked(root, rel)
    fd, st = _open_regular(path, os.O_WRONLY | os.O_APPEND)
    try:
        ident = (st.st_dev, st.st_ino)
        if expect is not None and ident != expect:
            raise IdentityChanged("identity changed")
        if st.st_nlink != 1:
            raise HardLinked(f"ledger file has {st.st_nlink} hard links: {path}")
        size_before = st.st_size
        try:
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
            durable_fsync(fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.ftruncate(fd, size_before)
                durable_fsync(fd)
            raise
    finally:
        os.close(fd)
    return ident


def read(root: Path, rel: PurePosixPath) -> tuple[bytes, tuple[int, int]] | None:
    walked = _walk(root, rel, missing_ok=True)
    if walked is None:
        return None
    _parent, path = walked
    try:
        fd, st = _open_regular(path, os.O_RDONLY)
    except FileNotFoundError:
        return None
    try:
        with os.fdopen(fd, "rb", closefd=False) as f:
            data = f.read()
    finally:
        os.close(fd)
    return data, (st.st_dev, st.st_ino)


def open_fd(root: Path, rel: PurePosixPath, *, create: bool) -> int:
    """Open a regular, singly linked file read-write; the caller owns the fd."""
    parent, path = _checked(root, rel)
    flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    created = False
    fd = -1
    try:
        if create:
            try:
                fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
                created = True
            except FileExistsError:
                pass
        if fd < 0:
            fd = os.open(path, flags)
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.ENXIO, errno.EISDIR):
            raise ValueError(f"not a regular file: {path}") from e
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"not a regular file: {path}")
        if st.st_nlink != 1:
            raise HardLinked(f"file has {st.st_nlink} hard links: {path}")
        if created:
            dfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                durable_fsync(dfd)
            finally:
                os.close(dfd)
    except BaseException:
        os.close(fd)
        raise
    return fd
