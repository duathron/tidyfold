"""The identity of a volume that survives a replug; the device number does not.

An identity is returned only for a file system that keeps both its own UUID and its inode numbers:

- macOS: APFS and HFS+, the volume UUID (`fgetattrlist`). exFAT and FAT also report something,
  but number their files anew.
- Linux: ext2/3/4. There `statvfs` `f_fsid` is made from the superblock UUID; on other file
  systems it can be made from the device number.

None means "cannot be recognised". A byte copy of a volume has the same identity.
"""

import ctypes
import os
import sys

_MAC_KEPT = (b"apfs", b"hfs")
_EXT_MAGIC = 0xEF53  # ext2, ext3 and ext4

_ATTR_BIT_MAP_COUNT = 5
_ATTR_VOL_INFO = 0x80000000
_ATTR_VOL_UUID = 0x00040000
_ATTR_VOL_FSTYPENAME = 0x00100000


class _AttrList(ctypes.Structure):
    _fields_ = [
        ("bitmapcount", ctypes.c_uint16),
        ("reserved", ctypes.c_uint16),
        ("commonattr", ctypes.c_uint32),
        ("volattr", ctypes.c_uint32),
        ("dirattr", ctypes.c_uint32),
        ("fileattr", ctypes.c_uint32),
        ("forkattr", ctypes.c_uint32),
    ]


def _kind(data: bytes) -> bytes | None:
    """The file system name in the answer of `fgetattrlist`: length, 16 bytes UUID, then
    (offset, length) of the name."""
    at = 20  # the reference to the name; its offset counts from here
    if len(data) < at + 8:
        return None
    total = int.from_bytes(data[:4], sys.byteorder)
    offset = int.from_bytes(data[at : at + 4], sys.byteorder, signed=True)
    length = int.from_bytes(data[at + 4 : at + 8], sys.byteorder)
    start = at + offset
    if offset < 8 or start + length > min(total, len(data)):
        return None
    return data[start : start + length].rstrip(b"\0")


def _from_attributes(data: bytes) -> str | None:
    kind, uuid = _kind(data), data[4:20]
    if kind not in _MAC_KEPT or not any(uuid):
        return None
    return f"mac:{uuid.hex()}"


def _from_statfs(f_type: int, fsid: int) -> str | None:
    if f_type != _EXT_MAGIC or not fsid:
        return None
    return f"ext:{fsid:x}"


def _attributes(libc: ctypes.CDLL, fd: int) -> bytes | None:
    volattr = _ATTR_VOL_INFO | _ATTR_VOL_UUID | _ATTR_VOL_FSTYPENAME
    wanted = _AttrList(_ATTR_BIT_MAP_COUNT, 0, 0, volattr, 0, 0, 0)
    libc.fgetattrlist.argtypes = [
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_ulong,
    ]
    buf = ctypes.create_string_buffer(256)
    if libc.fgetattrlist(fd, ctypes.byref(wanted), buf, len(buf), 0) != 0:
        return None
    return buf.raw


def _mac(libc: ctypes.CDLL, fd: int) -> str | None:
    data = _attributes(libc, fd)
    return None if data is None else _from_attributes(data)


def _linux(libc: ctypes.CDLL, fd: int) -> str | None:
    libc.fstatfs.argtypes = [ctypes.c_int, ctypes.c_void_p]
    buf = ctypes.create_string_buffer(512)  # more than `struct statfs` on any machine
    if libc.fstatfs(fd, buf) != 0:
        return None
    f_type = ctypes.c_long.from_buffer(buf).value  # the first field
    try:
        fsid = os.fstatvfs(fd).f_fsid
    except OSError:
        return None
    return _from_statfs(f_type, fsid)


def file_system(fd: int) -> bytes | None:
    """macOS only: `b"apfs"`, `b"hfs"`, ... of the volume that holds `fd`; else None."""
    if sys.platform != "darwin":
        return None
    data = _attributes(ctypes.CDLL(None), fd)
    return None if data is None else _kind(data)


def identity(fd: int) -> str | None:
    """The identity of the volume that holds the open object `fd`."""
    if sys.platform == "darwin":
        return _mac(ctypes.CDLL(None), fd)
    if sys.platform == "linux":
        return _linux(ctypes.CDLL(None), fd)
    return None
