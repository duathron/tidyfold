"""Folder locks (A3e): shared flock above the target, exclusive flock on the target."""

import errno
import fcntl
import os
import subprocess
import sys
from pathlib import Path

import pytest

from tidyfold import lock

SH = fcntl.LOCK_SH | fcntl.LOCK_NB
EX = fcntl.LOCK_EX | fcntl.LOCK_NB


def mk(tmp_path, *names):
    out = []
    for n in names:
        p = tmp_path / n
        p.mkdir(parents=True, exist_ok=True)
        out.append(p)
    return out if len(out) > 1 else out[0]


def open_fds():
    return len(os.listdir("/dev/fd"))


def hold(path):
    real, key = lock.resolve(Path(path))
    return real, lock._hold_folders(real, key)


def key_of(path):
    st = os.stat(path)
    return (st.st_dev, st.st_ino)


def test_sibling_allowed_with_folder_locks(tmp_path):
    a, b = mk(tmp_path, "p/a", "p/b")
    _real, held = hold(a)
    try:
        _real, other = hold(b)
        lock._close_all(other)
    finally:
        lock._close_all(held)


def test_hold_folders_conflicts(tmp_path):
    x, y = mk(tmp_path, "x", "x/y")
    rx = os.path.realpath(x)
    # held x: the same folder is busy at x
    _r, held = hold(x)
    try:
        with pytest.raises(lock.LockBusy) as e:
            hold(x)
        assert e.value.other == rx
    finally:
        lock._close_all(held)
    # held x/y: x is busy at x (its shared lock)
    _r, held = hold(y)
    try:
        with pytest.raises(lock.LockBusy) as e:
            hold(x)
        assert e.value.other == rx
    finally:
        lock._close_all(held)
    # held x: x/y is busy at x, found in ancestor position
    _r, held = hold(x)
    try:
        with pytest.raises(lock.LockBusy) as e:
            hold(y)
        assert e.value.other == rx
    finally:
        lock._close_all(held)


@pytest.mark.parametrize("where", ["root", "middle", "target"])
def test_unlockable_folder_is_refused(tmp_path, monkeypatch, where):
    p, x = mk(tmp_path, "p", "p/x")
    real, key = lock.resolve(x)
    folder = {"root": "/", "middle": os.path.realpath(p), "target": real}[where]
    bad = key_of(folder)
    real_flock = fcntl.flock

    def fake(fd, op):
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) == bad:
            raise OSError(errno.ENOTSUP, "no flock here")
        return real_flock(fd, op)

    monkeypatch.setattr(lock.fcntl, "flock", fake)
    before = open_fds()
    with pytest.raises(lock.LockError) as e:
        lock._hold_folders(real, key)
    assert str(e.value).startswith(f"cannot lock folder {folder}:")
    assert open_fds() == before


def test_changed_target_is_refused(tmp_path):
    x = mk(tmp_path, "x")
    real, key = lock.resolve(x)
    os.rename(x, tmp_path / "x_old")
    x.mkdir()
    before = open_fds()
    with pytest.raises(lock.LockError, match="target folder changed"):
        lock._hold_folders(real, key)
    assert open_fds() == before


def test_link_in_the_path_is_refused(tmp_path):
    base = os.path.realpath(tmp_path)
    mk(tmp_path, "a/b")
    key = key_of(tmp_path / "a" / "b")
    os.rename(tmp_path / "a", tmp_path / "a_real")
    (tmp_path / "a").symlink_to(tmp_path / "a_real")
    before = open_fds()
    with pytest.raises(lock.LockError) as e:
        lock._hold_folders(f"{base}/a/b", key)
    assert str(e.value).startswith(f"cannot lock folder {base}/a:")
    assert open_fds() == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores folder modes")
def test_search_only_folder_above(tmp_path):
    p, x = mk(tmp_path, "p", "p/x")
    real, key = lock.resolve(x)
    p.chmod(0o100)
    try:
        if sys.platform == "darwin":
            lock._close_all(lock._hold_folders(real, key))
        else:
            with pytest.raises(lock.LockError) as e:
                lock._hold_folders(real, key)
            assert str(e.value).startswith(f"cannot lock folder {os.path.realpath(p)}:")
    finally:
        p.chmod(0o700)


BUSY_CHILD = """
import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY | os.O_DIRECTORY)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    print("free")
except BlockingIOError:
    print("busy")
"""


def test_icloud_drive_folder_lock():
    # HOME is a per-test fake (conftest), so the real folder comes from the password database.
    import pwd

    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    folder = real_home / "Library" / "Mobile Documents" / "com~apple~CloudDocs"
    if not folder.is_dir():
        pytest.skip("no iCloud Drive folder on this computer")
    real, key = lock.resolve(folder)
    held = lock._hold_folders(real, key)
    try:
        out = subprocess.run(
            [sys.executable, "-c", BUSY_CHILD, real],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert out.stdout.strip() == "busy"
    finally:
        lock._close_all(held)


@pytest.mark.timeout(10)
def test_fifo_in_place_of_a_folder(tmp_path):
    f = tmp_path / "f"
    os.mkfifo(f)
    with pytest.raises(lock.LockError):
        lock._hold_folders(str(f), key_of(tmp_path))


def test_root_target_takes_one_exclusive_lock(monkeypatch):
    ops = []

    def record(fd, op):
        st = os.fstat(fd)
        ops.append(((st.st_dev, st.st_ino), op))

    monkeypatch.setattr(lock.fcntl, "flock", record)
    before = open_fds()
    fds = lock._hold_folders("/", key_of("/"))
    assert ops == [(key_of("/"), EX)]
    assert len(fds) == 1
    lock._close_all(fds)
    assert open_fds() == before
