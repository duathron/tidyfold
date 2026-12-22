"""Read-only folder descriptors: the one way down from the target folder.

Nothing here changes anything, so no `require_mutating`: `plan`, the dry run and `apply` share
it. Every step is opened relative to its parent without following links; which folders may be
entered is the caller's decision (`check`).
"""

import os
from collections.abc import Callable

from tidyfold import view

_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


class FolderRefused(view.UserError):
    private_text = "a folder is not the one expected, or its path is not allowed"

    def __init__(self) -> None:
        super().__init__(self.private_text)


def _identity(st: os.stat_result) -> tuple[int, int]:
    return st.st_dev, st.st_ino


def open_root(path: str, key: tuple[int, int]) -> int:
    """Open the target folder; it must be the object `key` names. The caller closes the fd."""
    fd = os.open(path, _FLAGS)
    try:
        if _identity(os.fstat(fd)) != key:
            raise FolderRefused
    except BaseException:
        os.close(fd)
        raise
    return fd


def dir_chain(
    root_fd: int,
    rel: str,
    check: Callable[[int, str, os.stat_result], None] | None = None,
) -> int:
    """Open `rel` below `root_fd` ("" is the root again). The caller closes the fd.

    `check(parent_fd, name, lstat)` sees every component before it is opened and may raise.
    """
    parts = rel.split("/") if rel else []
    if any(part in ("", ".", "..") for part in parts):
        raise FolderRefused
    fd = os.dup(root_fd)
    try:
        device = os.fstat(fd).st_dev
        for part in parts:
            seen = os.stat(part, dir_fd=fd, follow_symlinks=False)
            if seen.st_dev != device:
                raise FolderRefused
            if check is not None:
                check(fd, part, seen)
            below = os.open(part, _FLAGS, dir_fd=fd)
            os.close(fd)
            fd = below
            if _identity(os.fstat(fd)) != _identity(seen):
                raise FolderRefused
    except BaseException:
        os.close(fd)
        raise
    return fd
