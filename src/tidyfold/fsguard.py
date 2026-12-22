"""The only module that changes the user's folder.

Every public function calls `cli.require_mutating()` first and works on folder descriptors plus
one name, never on a path. A move never replaces anything and never falls back to another rename
or to a copy. Every change is made durable before the function returns; if that fails after the
change, `NotDurable` tells the caller that the change happened.
"""

import contextlib
import ctypes
import errno
import os
import secrets
import stat
import sys
from collections.abc import Callable, Collection, Iterator

from tidyfold import cli, datafs, folders, names, view

_RENAME_EXCL = 0x4  # macOS <stdio.h>
_RENAME_NOREPLACE = 0x1  # Linux <linux/fs.h>
_SYS_RENAMEAT2 = {"x86_64": 316, "aarch64": 276}
_UNSUPPORTED = frozenset({errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS})
_OPEN_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_DS_STORE = ".DS_Store"


class NoReplaceUnsupported(OSError, view.UserError):
    private_text = "this file system cannot move without replacing; nothing was moved"

    def __init__(self) -> None:
        super().__init__(self.private_text)


class NotDurable(OSError, view.UserError):
    private_text = "a change was made in the folder but could not be confirmed on disk"

    def __init__(self) -> None:
        super().__init__(self.private_text)


class NameRefused(view.UserError):
    private_text = "a name is not allowed here"

    def __init__(self) -> None:
        super().__init__(self.private_text)


def _one_name(name: str) -> None:
    if name in ("", ".", "..") or "/" in name or "\0" in name:
        raise NameRefused


def _identity(st: os.stat_result) -> tuple[int, int]:
    return st.st_dev, st.st_ino


def _native() -> Callable[[int, bytes, int, bytes], int]:
    """The platform's rename that never replaces; the call returns 0 or an errno."""
    libc = ctypes.CDLL(None, use_errno=True)
    prefix: tuple[int, ...] = ()
    if sys.platform == "darwin":
        function, flag = libc.renameatx_np, _RENAME_EXCL
    elif sys.platform == "linux" and hasattr(libc, "renameat2"):
        function, flag = libc.renameat2, _RENAME_NOREPLACE
    elif sys.platform == "linux" and os.uname().machine in _SYS_RENAMEAT2:
        function, flag = libc.syscall, _RENAME_NOREPLACE
        prefix = (_SYS_RENAMEAT2[os.uname().machine],)
    else:
        return lambda *args: errno.ENOSYS
    function.argtypes = [ctypes.c_long] * len(prefix) + [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    function.restype = ctypes.c_long if prefix else ctypes.c_int

    def call(src_fd: int, src: bytes, dst_fd: int, dst: bytes) -> int:
        ctypes.set_errno(0)
        if function(*prefix, src_fd, src, dst_fd, dst, flag) == 0:
            return 0
        return ctypes.get_errno()

    return call


def noreplace_supported(root_fd: int) -> bool:
    """Move a fresh empty probe file inside the folder, then take it away again.

    A missing source would prove nothing: the kernel answers ENOENT before the file system sees
    the flag.
    """
    cli.require_mutating()
    rename = _native()
    src, dst = (f".tidyfold-probe-{secrets.token_hex(16)}" for _ in range(2))
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
    os.close(os.open(src, flags, 0o600, dir_fd=root_fd))
    try:
        error = rename(root_fd, os.fsencode(src), root_fd, os.fsencode(dst))
    finally:
        for name in (src, dst):  # both names are random: only the probe can carry them
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=root_fd)
    if error and error not in _UNSUPPORTED:
        raise OSError(error, os.strerror(error))
    return not error


def _into_itself(src_fd: int, src: str, dst_fd: int) -> bool:
    """True iff the destination folder is the source or lies inside it."""
    moved = _identity(os.stat(src, dir_fd=src_fd, follow_symlinks=False))
    path, last = ".", None
    while True:
        here = _identity(os.stat(path, dir_fd=dst_fd))
        if here == moved:
            return True
        if here == last:  # the top is its own parent
            return False
        path, last = path + "/..", here


def move_noreplace(src_fd: int, src: str, dst_fd: int, dst: str) -> os.stat_result:
    """Move one entry; returns the lstat of the destination name taken right after the move."""
    cli.require_mutating()
    _one_name(src)
    _one_name(dst)
    error = _native()(src_fd, os.fsencode(src), dst_fd, os.fsencode(dst))
    if error:
        # EINVAL also means "a folder into itself", which says nothing about the file system.
        if error in _UNSUPPORTED and not (
            error == errno.EINVAL and _into_itself(src_fd, src, dst_fd)
        ):
            raise NoReplaceUnsupported
        raise OSError(error, os.strerror(error))
    with _changed():
        moved = os.stat(dst, dir_fd=dst_fd, follow_symlinks=False)
        datafs.durable_fsync(src_fd)
        datafs.durable_fsync(dst_fd)
    return moved


@contextlib.contextmanager
def _changed() -> Iterator[None]:
    """Wraps what follows a change: its failure must not look like "nothing happened"."""
    try:
        yield
    except OSError as e:
        raise NotDurable from e


def _make_dir(dir_fd: int, name: str, mode: int, exact: bool) -> tuple[int, int]:
    os.mkdir(name, mode, dir_fd=dir_fd)
    with _changed():
        fd = os.open(name, _OPEN_DIR, dir_fd=dir_fd)
        try:
            if exact:
                os.fchmod(fd, mode)  # mkdir applied the umask
            made = _identity(os.fstat(fd))
        finally:
            os.close(fd)
        datafs.durable_fsync(dir_fd)
    return made


def mkdir_one(dir_fd: int, name: str, *, allow: Collection[str] = ()) -> tuple[int, int]:
    """Make a new folder (0755 minus umask); `allow` holds the fixed catch-all names."""
    cli.require_mutating()
    _one_name(name)
    if not (names.safe_dir(name) or name in allow):
        raise NameRefused
    return _make_dir(dir_fd, name, 0o755, exact=False)


def restore_dir(dir_fd: int, name: str, mode: int) -> tuple[int, int]:
    """For undo: bring back a removed folder under any single name, with exactly `mode`."""
    cli.require_mutating()
    _one_name(name)
    return _make_dir(dir_fd, name, mode & 0o777, exact=True)


def rmdir_at(dir_fd: int, name: str, key: tuple[int, int]) -> None:
    """Remove the empty folder `name`, only if it is the object `key` names."""
    cli.require_mutating()
    _one_name(name)
    fd = os.open(name, _OPEN_DIR, dir_fd=dir_fd)
    try:
        if _identity(os.fstat(fd)) != key:
            raise folders.FolderRefused
        os.rmdir(name, dir_fd=dir_fd)
    finally:
        os.close(fd)
    with _changed():
        datafs.durable_fsync(dir_fd)


def _listing(dir_fd: int) -> list[str]:
    """The folder's names, read through a fresh descriptor.

    On Linux overlayfs the first listing of a descriptor opened earlier can miss later entries.
    """
    fd = os.open(".", _OPEN_DIR, dir_fd=dir_fd)
    try:
        return os.listdir(fd)
    finally:
        os.close(fd)


def unlink_ds_store(dir_fd: int) -> bool:
    """Remove a regular file named exactly `.DS_Store`; False if there is none."""
    cli.require_mutating()
    # The listing, not lstat: a case-insensitive volume also finds `.ds_store`.
    if _DS_STORE not in _listing(dir_fd):
        return False
    if not stat.S_ISREG(os.stat(_DS_STORE, dir_fd=dir_fd, follow_symlinks=False).st_mode):
        return False
    os.unlink(_DS_STORE, dir_fd=dir_fd)
    with _changed():
        datafs.durable_fsync(dir_fd)
    return True
