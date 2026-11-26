"""Cloud placeholder status (D22, R5): is an entry's content on this disk, or only in the cloud.

Only metadata is read (``os.lstat``); content is never opened, so nothing is downloaded.
``SF_DATALESS`` comes from ``<sys/stat.h>``; ``stat.SF_DATALESS`` is missing on Python 3.12,
so the constant is defined here. Callers must use ``Status.cloud``, never compare to ``CLOUD``.
"""

import enum
import os
import sys

SF_DATALESS = 0x40000000


class Status(enum.StrEnum):
    LOCAL = "local"
    CLOUD = "cloud"
    NOT_MACOS = "not_macos"
    UNKNOWN = "unknown"

    @property
    def cloud(self) -> bool:
        return self in (Status.CLOUD, Status.UNKNOWN)


def _darwin(platform: str | None) -> bool:
    return (platform if platform is not None else sys.platform) == "darwin"


def of_stat(st: os.stat_result, *, platform: str | None = None) -> Status:
    if not _darwin(platform):
        return Status.NOT_MACOS
    flags = getattr(st, "st_flags", None)
    if not isinstance(flags, int):
        return Status.UNKNOWN
    return Status.CLOUD if flags & SF_DATALESS else Status.LOCAL


def status(path: str | os.PathLike[str], *, platform: str | None = None) -> Status:
    if not _darwin(platform):
        return Status.NOT_MACOS
    try:
        st = os.lstat(path)
    except OSError:
        return Status.UNKNOWN
    return of_stat(st, platform="darwin")
