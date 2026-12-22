"""Folder locks (A3e): shared flock above the target, exclusive flock on the target."""

import errno
import fcntl
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tidyfold import lock
from tidyfold.paths import ensure_data_root

SH = fcntl.LOCK_SH | fcntl.LOCK_NB
EX = fcntl.LOCK_EX | fcntl.LOCK_NB


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "root"
    ensure_data_root(r)
    return r


def lock_file(root, folder):
    lock.lock_dir(root)
    st = os.stat(folder)
    return root / lock.lock_name((st.st_dev, st.st_ino))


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


@pytest.mark.parametrize("where", ["root", "grandparent", "middle", "target"])
def test_unlockable_folder_is_refused(tmp_path, monkeypatch, where):
    g, p, x = mk(tmp_path, "g", "g/p", "g/p/x")
    real, key = lock.resolve(x)
    folder = {
        "root": "/",
        "grandparent": os.path.realpath(g),
        "middle": os.path.realpath(p),
        "target": real,
    }[where]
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


def test_interrupt_in_the_walk_closes_every_fd(tmp_path, monkeypatch):
    x = mk(tmp_path, "g/p/x")
    real, key = lock.resolve(x)
    real_flock = fcntl.flock
    calls = []

    def fake(fd, op):
        calls.append(op)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real_flock(fd, op)

    monkeypatch.setattr(lock.fcntl, "flock", fake)
    before = open_fds()
    with pytest.raises(KeyboardInterrupt):
        lock._hold_folders(real, key)
    assert len(calls) == 2
    assert open_fds() == before
    monkeypatch.undo()
    lock._close_all(lock._hold_folders(real, key))
    assert open_fds() == before


def test_changed_target_is_refused(tmp_path):
    x = mk(tmp_path, "x")
    real, key = lock.resolve(x)
    os.rename(x, tmp_path / "x_old")
    x.mkdir()
    before = open_fds()
    with pytest.raises(lock.LockError, match=r"^target folder changed: "):
        lock._hold_folders(real, key)
    assert open_fds() == before


def test_link_at_any_position_is_refused(tmp_path):
    x = mk(tmp_path, "a/b/c/d/x")
    real, key = lock.resolve(x)
    base = os.path.realpath(tmp_path)
    # the folders above tmp_path cannot be replaced by the test; derive the ones that can
    inside = [f for f, _ in _chain(real) if f == base or f.startswith(base + "/")]
    assert len(inside) == 6
    before = open_fds()
    for i, folder in enumerate(inside):
        os.rename(folder, folder + "_real")
        os.symlink(folder + "_real", folder)
        try:
            with pytest.raises(lock.LockError) as e:
                lock._hold_folders(real, key)
            assert str(e.value).startswith(f"cannot lock folder {folder}:"), f"index {i}"
            assert open_fds() == before, f"index {i}"
        finally:
            os.rename(folder, folder + "_link")
            os.rename(folder + "_real", folder)
    lock._close_all(lock._hold_folders(real, key))
    assert open_fds() == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores folder modes")
def test_search_only_folder_above(tmp_path):
    p, x = mk(tmp_path, "p", "p/x")
    real, key = lock.resolve(x)
    p.chmod(0o100)
    try:
        if hasattr(os, "O_SEARCH"):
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


def _chain(real):
    """Every folder from `/` down to real, as (path, identity), derived from real itself."""
    parts = [p for p in real.split("/") if p]
    paths = ["/"] + ["/" + "/".join(parts[: i + 1]) for i in range(len(parts))]
    return [(path, key_of(path)) for path in paths]


def test_every_folder_gets_exactly_its_lock(tmp_path, monkeypatch):
    x = mk(tmp_path, "a/b/c/d/x")
    real, key = lock.resolve(x)
    chain = _chain(real)
    assert len(chain) >= 6
    ops = []

    def record(fd, op):
        st = os.fstat(fd)
        ops.append(((st.st_dev, st.st_ino), op))

    monkeypatch.setattr(lock.fcntl, "flock", record)
    before = open_fds()
    fds = lock._hold_folders(real, key)
    assert [i for i, _ in ops] == [ident for _, ident in chain]
    assert [op for _, op in ops[:-1]] == [SH] * (len(chain) - 1)
    assert ops[-1][1] == EX
    assert len(fds) == len(chain)
    lock._close_all(fds)
    assert open_fds() == before


def _fail_at(monkeypatch, ident, exc):
    def fake(fd, op):
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) == ident:
            raise exc

    monkeypatch.setattr(lock.fcntl, "flock", fake)


def test_busy_at_any_position_names_that_folder(tmp_path, monkeypatch):
    x = mk(tmp_path, "a/b/c/d/x")
    real, key = lock.resolve(x)
    chain = _chain(real)
    before = open_fds()
    for i, (folder, ident) in enumerate(chain):
        _fail_at(monkeypatch, ident, BlockingIOError(errno.EWOULDBLOCK, "busy"))
        with pytest.raises(lock.LockBusy) as e:
            lock._hold_folders(real, key)
        assert e.value.other == folder, f"index {i}"
        assert open_fds() == before, f"index {i}"
        monkeypatch.undo()


def test_unlockable_at_any_position_names_that_folder(tmp_path, monkeypatch):
    x = mk(tmp_path, "a/b/c/d/x")
    real, key = lock.resolve(x)
    chain = _chain(real)
    before = open_fds()
    for i, (folder, ident) in enumerate(chain):
        _fail_at(monkeypatch, ident, OSError(errno.ENOTSUP, "no flock here"))
        with pytest.raises(lock.LockError) as e:
            lock._hold_folders(real, key)
        assert str(e.value).startswith(f"cannot lock folder {folder}:"), f"index {i}"
        assert open_fds() == before, f"index {i}"
        monkeypatch.undo()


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


CHILD = """
import sys, time
from pathlib import Path
from tidyfold import lock
lock.acquire(Path(sys.argv[1]), Path(sys.argv[2]))
print("ready", flush=True)
time.sleep(60)
"""

SECOND = """
import sys
from pathlib import Path
from tidyfold import lock
try:
    lock.acquire(Path(sys.argv[1]), Path(sys.argv[2])).release()
except lock.LockBusy:
    print("busy")
    sys.exit(3)
print("acquired")
"""


def busy_for_each(root, *folders):
    for f in folders:
        with pytest.raises(lock.LockBusy):
            lock.acquire(root, f)


def test_moved_lock_file_still_refuses(root, tmp_path):
    p, x, y = mk(tmp_path, "p", "p/x", "p/x/y")
    elsewhere = mk(tmp_path, "elsewhere")
    with lock.acquire(root, x):
        os.rename(lock_file(root, x), elsewhere / "moved")
        busy_for_each(root, x, y, p)


def test_two_lock_roots_see_only_unmoved_conflicts(tmp_path):
    """Witness for residual A3f-R7: a second normal user has a lock folder of their own.

    The two roots stand in for two users: neither sees the other's lock files. The folder
    locks alone refuse the same folder, its child and its parent while nothing has moved.
    Once the held folder has moved, the other user gets the folder above its new place.
    """
    p, x, y = mk(tmp_path, "p", "p/x", "p/x/y")
    q = mk(tmp_path, "q")
    root_a, root_b = tmp_path / "root_a", tmp_path / "root_b"
    ensure_data_root(root_a)
    ensure_data_root(root_b)
    with lock.acquire(root_a, x):
        busy_for_each(root_b, x, y, p)
        os.rename(x, q / "x")
        lock.acquire(root_b, q).release()


def test_moved_target_and_lock_file(root, tmp_path):
    x = mk(tmp_path, "p/x")
    q = mk(tmp_path, "q")
    mk(tmp_path, "p/x/y")
    elsewhere = mk(tmp_path, "elsewhere")
    with lock.acquire(root, x):
        os.rename(lock_file(root, x), elsewhere / "moved")
        os.rename(x, q / "x2")
        busy_for_each(root, q / "x2", q / "x2" / "y")
        # residual A3e-R6: a folder above the new place is not covered
        lock.acquire(root, q).release()


def test_deep_ancestor_and_descendant_conflict(root, tmp_path):
    a, b, c, d = mk(tmp_path, "a", "a/b", "a/b/c", "a/b/c/d")
    elsewhere = mk(tmp_path, "elsewhere")
    # held d, lock file gone: only the folder layer can refuse every ancestor
    with lock.acquire(root, d):
        os.rename(lock_file(root, d), elsewhere / "moved_d")
        for folder in (a, b, c):
            with pytest.raises(lock.LockBusy) as e:
                lock.acquire(root, folder)
            assert e.value.other == os.path.realpath(folder)
    # held a, lock file gone: every descendant is refused at a, the held folder
    with lock.acquire(root, a):
        os.rename(lock_file(root, a), elsewhere / "moved_a")
        with pytest.raises(lock.LockBusy) as e:
            lock.acquire(root, d)
        assert e.value.other == os.path.realpath(a)


def test_release_closes_folders_when_file_close_fails(root, tmp_path, monkeypatch):
    x = mk(tmp_path, "x")
    before = open_fds()
    lk = lock.acquire(root, x)
    file_fd = lk._fd
    real_close = os.close
    failed = []

    def fake(fd):
        real_close(fd)
        if fd == file_fd and not failed:
            failed.append(fd)
            raise OSError(errno.EBADF, "bad file descriptor")

    monkeypatch.setattr(lock.os, "close", fake)
    with pytest.raises(OSError):
        lk.release()
    monkeypatch.undo()
    assert failed == [file_fd]
    assert open_fds() == before
    real, key = lock.resolve(x)
    lock._close_all(lock._hold_folders(real, key))
    assert open_fds() == before


def test_target_identity_checks_device(tmp_path, monkeypatch):
    x = mk(tmp_path, "x")
    real, key = lock.resolve(x)
    real_fstat = os.fstat

    def fake(fd):
        st = real_fstat(fd)
        if (st.st_dev, st.st_ino) == key:
            return SimpleNamespace(st_dev=st.st_dev + 1, st_ino=st.st_ino)
        return st

    monkeypatch.setattr(lock.os, "fstat", fake)
    before = open_fds()
    with pytest.raises(lock.LockError, match=r"^target folder changed: "):
        lock._hold_folders(real, key)
    assert open_fds() == before


def test_folder_refusal_comes_before_the_lock_file(root, tmp_path):
    x = mk(tmp_path, "x")
    root_b = tmp_path / "root_b"
    ensure_data_root(root_b)
    with lock.acquire(root, x), pytest.raises(lock.LockBusy):
        lock.acquire(root_b, x)
    # the refused run never reached its lock folder: no runs/locks written at all
    assert not (root_b / "runs" / "locks").exists()


def test_walk_opens_each_folder_relative_to_its_parent(tmp_path, monkeypatch):
    mk(tmp_path, "a/b", "other/b")
    real, key = lock.resolve(tmp_path / "a" / "b")
    real_open = os.open
    swapped = []

    def fake(path, flags, mode=0o777, *, dir_fd=None):
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if os.path.basename(str(path)) == "a" and not swapped:
            os.rename(tmp_path / "a", tmp_path / "a_real")
            (tmp_path / "a").symlink_to(tmp_path / "other")
            swapped.append(True)
        return fd

    monkeypatch.setattr(lock.os, "open", fake)
    held = lock._hold_folders(real, key)
    monkeypatch.undo()
    try:
        assert swapped == [True]
        probe = os.open(tmp_path / "a_real" / "b", os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, EX)
        finally:
            os.close(probe)
    finally:
        lock._close_all(held)


def test_moved_target_other_data_root(tmp_path):
    x = mk(tmp_path, "p/x")
    q = mk(tmp_path, "q")
    root_a, root_b = tmp_path / "root_a", tmp_path / "root_b"
    ensure_data_root(root_a)
    ensure_data_root(root_b)
    with lock.acquire(root_a, x):
        os.rename(x, q / "x2")
        # residual A3e-R6 (widened): a folder above the new place is not covered
        lock.acquire(root_b, q).release()
        with pytest.raises(lock.LockBusy):
            lock.acquire(root_b, q / "x2")


def _move(src, dst):
    os.rename(src, dst)


def _target_moved(w):
    (w / "q").mkdir()
    _move(w / "a" / "b" / "c", w / "q" / "c")
    return w / "q"


def _ancestor_moved(w):
    (w / "q").mkdir()
    _move(w / "a", w / "q" / "a")
    return w / "q"


def _target_replaced(w):
    _move(w / "a" / "b" / "c", w / "old_c")
    (w / "a" / "b" / "c").mkdir()
    return w / "a" / "b" / "c"


def _ancestor_replaced(w):
    _move(w / "a", w / "old_a")
    (w / "a" / "b" / "c").mkdir(parents=True)
    return w / "a"


@pytest.mark.parametrize(
    ("act", "held_is_there"),
    [
        (_target_moved, True),
        (_ancestor_moved, True),
        (_target_replaced, False),
        (_ancestor_replaced, False),
    ],
    ids=["target-moved", "ancestor-moved", "target-replaced", "ancestor-replaced"],
)
def test_repointed_path_is_seen_only_by_the_lock_file(tmp_path, act, held_is_there):
    # residual A3e-R6: what lies behind a path changes during the run
    mk(tmp_path, "w/a/b/c")
    w = tmp_path / "w"
    root_a, root_b = tmp_path / "root_a", tmp_path / "root_b"
    ensure_data_root(root_a)
    ensure_data_root(root_b)
    with lock.acquire(root_a, w / "a" / "b" / "c"):
        new_place = act(w)
        # another data root: the folder locks do not cover the new place (R6 as signed)
        lock.acquire(root_b, new_place).release()
        # the same lock root: the lock file decides by the held folder (A3f cells C2 and C3).
        # Where the held folder went, it still refuses; a new folder at the old path is another one.
        if held_is_there:
            with pytest.raises(lock.LockBusy):
                lock.acquire(root_a, new_place)
        else:
            lock.acquire(root_a, new_place).release()


@pytest.mark.skipif(sys.platform != "darwin", reason="firmlinks are a macOS feature")
def test_data_root_target_not_seen(tmp_path):
    data = "/System/Volumes/Data"
    if not os.path.isdir(data) or os.stat(data).st_dev != os.stat(tmp_path).st_dev:
        pytest.skip("temp folder is not on the Data volume")
    x = mk(tmp_path, "x")
    real, key = lock.resolve(x)
    held = lock._hold_folders(real, key)
    try:
        # residual A3e-R7: the Data root contains x but is not on its name chain
        other = lock._hold_folders(data, key_of(data))
        lock._close_all(other)
    finally:
        lock._close_all(held)


def test_busy_closes_every_folder_fd(root, tmp_path):
    x = mk(tmp_path, "x")
    with lock.acquire(root, x):
        before = open_fds()
        with pytest.raises(lock.LockBusy):
            lock.acquire(root, x)
        assert open_fds() == before


def test_release_closes_folders(root, tmp_path):
    x = mk(tmp_path, "x")
    before = open_fds()
    lk = lock.acquire(root, x)
    assert open_fds() > before
    lk.release()
    lk.release()
    assert open_fds() == before
    lock.acquire(root, x).release()
    assert open_fds() == before


def test_lock_file_failure_releases_folders(tmp_path):
    x = mk(tmp_path, "x")
    bad_root = tmp_path / "bad_root"
    bad_root.mkdir()
    (bad_root / "runs").write_text("not a folder")
    before = open_fds()
    with pytest.raises(lock.LockError):
        lock.acquire(bad_root, x)
    assert open_fds() == before
    real, key = lock.resolve(x)
    lock._close_all(lock._hold_folders(real, key))
    assert open_fds() == before


@pytest.mark.timeout(30)
def test_smoke_two_processes_moved_lock_file(root, tmp_path):
    x = mk(tmp_path, "x")
    elsewhere = mk(tmp_path, "elsewhere")
    a = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(root), str(x)],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert a.stdout.readline().strip() == b"ready"
        os.rename(lock_file(root, x), elsewhere / "moved")
        b = subprocess.run(
            [sys.executable, "-c", SECOND, str(root), str(x)],
            check=False,
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert (b.returncode, b.stdout.strip()) == (3, "busy")
    finally:
        os.killpg(a.pid, signal.SIGKILL)
        a.wait()
        a.stdout.close()
    lock.acquire(root, x).release()
