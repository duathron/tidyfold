import errno
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest

from tidyfold import cli, datafs, lock
from tidyfold.paths import ensure_data_root


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "root"
    ensure_data_root(r)
    return r


@pytest.fixture
def held(root):
    """Hold foreign lock files with LOCK_EX; closed at teardown."""
    fds = []

    def hold(folder: Path, content: bytes) -> Path:
        st = os.stat(folder)
        rel = lock.lock_name((st.st_dev, st.st_ino))
        lock.lock_dir(root)
        fd = datafs.open_fd(root, rel, create=True)
        fds.append(fd)
        os.pwrite(fd, content, 0)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return root / rel

    yield hold
    for fd in fds:
        os.close(fd)


def mk(tmp_path, *names):
    out = []
    for n in names:
        p = tmp_path / n
        p.mkdir(parents=True, exist_ok=True)
        out.append(p)
    return out if len(out) > 1 else out[0]


def lock_file(root, folder):
    lock.lock_dir(root)
    st = os.stat(folder)
    return root / lock.lock_name((st.st_dev, st.st_ino))


def is_free(path):
    fd = os.open(path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def test_acquire_record_busy_release(root, tmp_path):
    x = mk(tmp_path, "x")
    lk = lock.acquire(root, x)
    lf = lock_file(root, x)
    rec = json.loads(lf.read_text())
    assert rec == {"path": os.path.realpath(x), "pid": os.getpid()}
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, x)
    assert e.value.other == os.path.realpath(x)
    lk.release()
    lk.release()
    assert lf.exists()
    lock.acquire(root, x).release()


def test_context_manager_releases(root, tmp_path):
    x = mk(tmp_path, "x")
    with lock.acquire(root, x) as lk:
        assert lk.target == os.path.realpath(x)
        assert not is_free(lock_file(root, x))
    assert is_free(lock_file(root, x))


def test_symlink_alias_is_same_folder(root, tmp_path):
    x = mk(tmp_path, "x")
    (tmp_path / "alias").symlink_to(x)
    with lock.acquire(root, x), pytest.raises(lock.LockBusy):
        lock.acquire(root, tmp_path / "alias")


def test_descendant_blocked_by_ancestor(root, tmp_path):
    x, y = mk(tmp_path, "x", "x/y")
    with lock.acquire(root, x), pytest.raises(lock.LockBusy):
        lock.acquire(root, y)


def test_ancestor_blocked_by_descendant_then_free(root, tmp_path):
    x, y = mk(tmp_path, "x", "x/y")
    holder = lock.acquire(root, y)
    with pytest.raises(lock.LockBusy):
        lock.acquire(root, x)
    holder.release()
    lock.acquire(root, x).release()


def test_sibling_not_blocked(root, tmp_path):
    y, z = mk(tmp_path, "x/y", "x/z")
    with lock.acquire(root, y):
        lock.acquire(root, z).release()


def test_renamed_holder(root, tmp_path):
    (x,) = [mk(tmp_path, "x")]
    mk(tmp_path, "x/y", "u")
    with lock.acquire(root, x):
        os.rename(tmp_path / "x", tmp_path / "x2")
        with pytest.raises(lock.LockBusy):
            lock.acquire(root, tmp_path / "x2" / "y")
        with pytest.raises(lock.LockBusy) as e:
            lock.acquire(root, tmp_path / "u")
        assert e.value.other.startswith("unknown")


CHILD = """
import sys, time
from pathlib import Path
from tidyfold import lock
lock.acquire(Path(sys.argv[1]), Path(sys.argv[2]))
print("ready", flush=True)
time.sleep(60)
"""


@pytest.mark.timeout(10)
def test_crashed_holder_does_not_block(root, tmp_path):
    x = mk(tmp_path, "x")
    p = subprocess.Popen(
        [sys.executable, "-c", CHILD, str(root), str(x)],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert p.stdout.readline().strip() == b"ready"
        with pytest.raises(lock.LockBusy):
            lock.acquire(root, x)
        os.kill(p.pid, signal.SIGKILL)
        p.wait()
        lock.acquire(root, x).release()
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
        p.stdout.close()


def _valid_big(path):
    base = json.dumps({"path": str(path), "pad": ""}).encode()
    return json.dumps({"path": str(path), "pad": "a" * (70000 - len(base) + 0)}).encode()


KINDS = [b"", b"garbage", b"[]", b"null", b'{"path": 5}', b"\xff\xfe", "BIG", b"[" * 60000]


@pytest.mark.parametrize("content", KINDS, ids=range(len(KINDS)))
def test_held_hostile_content_is_unknown(root, tmp_path, held, content):
    p, child = mk(tmp_path, "p", "p/child")
    if content == "BIG":
        content = _valid_big(child)
        assert len(content) > 65536
    held(child, content)
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, p)
    assert e.value.other.startswith("unknown")


@pytest.mark.parametrize("content", KINDS, ids=range(len(KINDS)))
def test_unheld_content_ignored(root, tmp_path, content):
    p, child = mk(tmp_path, "p", "p/child")
    if content == "BIG":
        content = _valid_big(child)
    lf = lock_file(root, child)
    lf.write_bytes(content)
    lock.acquire(root, p).release()


def test_own_busy_with_deeply_nested_record(root, tmp_path, held):
    x = mk(tmp_path, "x")
    held(x, b"[" * 60000)
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, x)
    assert e.value.other.startswith("unknown")


def _deny(monkeypatch, name, create):
    real = lock.datafs.open_fd

    def fake(r, rel, *, create):
        if rel.name == name:
            raise PermissionError("denied")
        return real(r, rel, create=create)

    monkeypatch.setattr(lock.datafs, "open_fd", fake)


def test_foreign_open_oserror_is_unknown(root, tmp_path, monkeypatch):
    p, child = mk(tmp_path, "p", "p/child")
    lock_file(root, child).write_bytes(b"")
    _deny(monkeypatch, lock_file(root, child).name, False)
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, p)
    assert e.value.other == f"unknown ({lock_file(root, child).name})"
    assert is_free(lock_file(root, p))


def test_own_open_oserror_is_lock_error(root, tmp_path, monkeypatch):
    x = mk(tmp_path, "x")
    _deny(monkeypatch, lock_file(root, x).name, True)
    with pytest.raises(lock.LockError) as e:
        lock.acquire(root, x)
    assert lock_file(root, x).name in str(e.value)
    assert not lock_file(root, x).exists()


@pytest.mark.parametrize("fname", ["lock-1-2\n", "lock-\u0661-\u0662"])
def test_odd_names_ignored_by_scan(root, tmp_path, fname):
    x = mk(tmp_path, "x")
    fd = os.open(lock.lock_dir(root) / fname, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock.acquire(root, x).release()
    finally:
        os.close(fd)


def test_foreign_symlink(root, tmp_path):
    p, child = mk(tmp_path, "p", "p/child")
    target = tmp_path / "tgt"
    target.write_text("t")
    lock_file(root, child).symlink_to(target)
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, p)
    assert e.value.other.startswith("unknown")
    assert target.read_text() == "t"


@pytest.mark.timeout(10)
def test_foreign_fifo(root, tmp_path):
    p, child = mk(tmp_path, "p", "p/child")
    os.mkfifo(lock_file(root, child))
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, p)
    assert e.value.other.startswith("unknown")


def test_foreign_hard_link(root, tmp_path):
    p, child = mk(tmp_path, "p", "p/child")
    other = tmp_path / "other"
    other.write_text("o")
    os.link(other, lock_file(root, child))
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, p)
    assert e.value.other.startswith("unknown")


def test_own_symlink(root, tmp_path):
    x = mk(tmp_path, "x")
    target = tmp_path / "tgt"
    target.write_text("t")
    lock_file(root, x).symlink_to(target)
    with pytest.raises(lock.LockError):
        lock.acquire(root, x)
    assert target.read_text() == "t"


def test_own_hard_link(root, tmp_path):
    x = mk(tmp_path, "x")
    other = tmp_path / "other"
    other.write_text("o")
    os.link(other, lock_file(root, x))
    with pytest.raises(lock.LockError):
        lock.acquire(root, x)
    assert other.read_text() == "o"


def test_order_and_race(root, tmp_path, monkeypatch):
    x, y = mk(tmp_path, "x", "x/y")
    runs = str(root / lock.LOCK_DIR)
    real = os.listdir
    state = {"calls": 0, "first": True, "nested": None}

    def wrapper(path="."):
        if str(path) != runs:
            return real(path)
        state["calls"] += 1
        assert not is_free(lock_file(root, x))
        if state["first"]:
            state["first"] = False
            try:
                lock.acquire(root, y)
            except lock.LockBusy:
                state["nested"] = "busy"
        return real(path)

    monkeypatch.setattr(lock.os, "listdir", wrapper)
    lk = lock.acquire(root, x)
    lk.release()
    assert state["calls"] >= 1
    assert state["nested"] == "busy"


def test_unexpected_exception_releases(root, tmp_path, monkeypatch):
    p, child = mk(tmp_path, "p", "p/child")
    holder = lock.acquire(root, child)

    def boom(inner, outer):
        raise RuntimeError("boom")

    monkeypatch.setattr(lock.paths, "is_within", boom)
    with pytest.raises(RuntimeError):
        lock.acquire(root, p)
    assert is_free(lock_file(root, p))
    holder.release()


def test_is_within_oserror_is_unknown(root, tmp_path, monkeypatch):
    p, child = mk(tmp_path, "p", "p/child")
    holder = lock.acquire(root, child)

    def bad(inner, outer):
        raise OSError("x")

    monkeypatch.setattr(lock.paths, "is_within", bad)
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, p)
    assert e.value.other.startswith("unknown")
    holder.release()


def test_resolve(root, tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    d = mk(tmp_path, "d")
    (tmp_path / "ln").symlink_to(d)
    with pytest.raises(lock.BadTarget):
        lock.resolve(tmp_path / "missing")
    with pytest.raises(lock.BadTarget):
        lock.resolve(f)
    real, key = lock.resolve(tmp_path / "ln")
    st = os.stat(d)
    assert real == os.path.realpath(d)
    assert key == (st.st_dev, st.st_ino)
    with pytest.raises(lock.BadTarget):
        lock.acquire(root, tmp_path / "missing")
    assert os.listdir(root / "runs") == []


def test_lock_name():
    assert lock.lock_name((3, 4)) == PurePosixPath("runs/locks/private/lock-3-4")


def test_record_only_under_private(root, tmp_path):
    x = mk(tmp_path, "x-zqdir")
    lk = lock.acquire(root, x)
    needle = os.path.realpath(x).encode()
    hits = []
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            full = Path(dirpath) / f
            if needle in full.read_bytes():
                hits.append(full.relative_to(root).as_posix())
    assert hits
    assert all(h.startswith("runs/locks/private/") for h in hits)
    assert not [n for n in os.listdir(root / "runs") if n.startswith("lock-")]
    lk.release()


def test_lock_dir_modes(root):
    old = os.umask(0o022)
    try:
        d = lock.lock_dir(root)
        again = lock.lock_dir(root)
    finally:
        os.umask(old)
    assert d == again == root / lock.LOCK_DIR
    assert stat.S_IMODE(os.lstat(root / "runs" / "locks").st_mode) == 0o700
    assert stat.S_IMODE(os.lstat(root / "runs" / "locks" / "private").st_mode) == 0o700


@pytest.mark.parametrize("case", ["symlink", "file"])
def test_lock_dir_unsafe(root, tmp_path, case):
    x = mk(tmp_path, "x")
    elsewhere = mk(tmp_path, "elsewhere")
    os.chmod(elsewhere, 0o755)
    if case == "symlink":
        (root / "runs" / "locks").symlink_to(elsewhere)
    else:
        (root / "runs" / "locks").mkdir()
        (root / "runs" / "locks" / "private").write_text("f")
    with pytest.raises(lock.LockError) as e:
        lock.acquire(root, x)
    assert str(e.value).startswith("lock folder unusable: ")
    if case == "symlink":
        assert os.listdir(elsewhere) == []
        assert stat.S_IMODE(os.lstat(elsewhere).st_mode) == 0o755


def test_lock_dir_concurrent_mkdir(root, monkeypatch):
    real = os.mkdir

    def racing(path, mode=0o777, **kw):
        real(path, mode, **kw)
        raise FileExistsError(17, "exists")

    monkeypatch.setattr(lock.os, "mkdir", racing)
    d = lock.lock_dir(root)
    assert d.is_dir()


def test_lock_dir_other_oserror(root, monkeypatch):
    def denied(path, mode=0o777, **kw):
        raise PermissionError(13, "no")

    monkeypatch.setattr(lock.os, "mkdir", denied)
    with pytest.raises(lock.LockError) as e:
        lock.lock_dir(root)
    assert str(e.value).startswith("lock folder unusable: ")
    assert str(e.value) == f"lock folder unusable: {root / 'runs' / 'locks'}: [Errno 13] no"


def spy_open_fd(monkeypatch, name):
    """Record every fd that datafs.open_fd returns for the lock file called name."""
    fds = []
    real = lock.datafs.open_fd

    def spy(r, rel, *, create):
        fd = real(r, rel, create=create)
        if rel.name == name:
            fds.append(fd)
        return fd

    monkeypatch.setattr(lock.datafs, "open_fd", spy)
    return fds


def assert_closed(fd):
    with pytest.raises(OSError) as e:
        os.fstat(fd)
    assert e.value.errno == errno.EBADF


def test_lock_dir_refuses_a_link_planted_during_mkdir(root, tmp_path, monkeypatch):
    elsewhere = mk(tmp_path, "elsewhere")
    locks = root / "runs" / "locks"
    real = os.mkdir

    def planting(path, *args, **kw):
        if Path(path) == locks:
            os.symlink(elsewhere, path)
            raise FileExistsError(17, "exists")
        return real(path, *args, **kw)

    monkeypatch.setattr(lock.os, "mkdir", planting)
    with pytest.raises(lock.LockError) as e:
        lock.lock_dir(root)
    assert str(e.value) == f"lock folder unusable: {locks}"
    assert os.listdir(elsewhere) == []


def test_holder_check_oserror_is_unknown(root, tmp_path, held, monkeypatch):
    x, y = mk(tmp_path, "x", "y")
    held(y, b"{}")

    def denied(real, hkey):
        raise PermissionError(13, "no")

    monkeypatch.setattr(lock, "_inside_holder", denied)
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, x)
    assert e.value.other == f"unknown ({lock_file(root, y).name})"
    assert is_free(lock_file(root, x))


def test_scan_releases_other_lock_files(root, tmp_path):
    x, y = mk(tmp_path, "x", "y")
    lock.acquire(root, y).release()
    lx = lock.acquire(root, x)
    ly = None
    try:
        ly = lock.acquire(root, y)
    finally:
        lx.release()
        if ly is not None:
            ly.release()


def test_other_flock_error_is_raised_and_closed(root, tmp_path, monkeypatch):
    x = mk(tmp_path, "x")

    def no_locks(fd, op):
        raise OSError(errno.ENOLCK, "no locks")

    fds = spy_open_fd(monkeypatch, lock_file(root, x).name)
    with monkeypatch.context() as m:
        m.setattr(lock.fcntl, "flock", no_locks)
        with pytest.raises(OSError) as e:
            lock.acquire(root, x)
    assert e.value.errno == errno.ENOLCK
    assert len(fds) == 1
    assert_closed(fds[0])


def test_busy_own_lock_closes_its_file(root, tmp_path, held, monkeypatch):
    x = mk(tmp_path, "x")
    held(x, b"garbage")
    fds = spy_open_fd(monkeypatch, lock_file(root, x).name)
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, x)
    assert e.value.other == f"unknown ({lock_file(root, x).name})"
    assert len(fds) == 1
    assert_closed(fds[0])


def test_lock_file_that_vanished_is_skipped(root, tmp_path, monkeypatch):
    x = mk(tmp_path, "x")
    locks = root / lock.LOCK_DIR
    real = os.listdir

    def listing(path="."):
        if Path(path) == locks:
            return ["lock-1-2", *real(path)]
        return real(path)

    monkeypatch.setattr(lock.os, "listdir", listing)
    lock.acquire(root, x).release()
    assert not (root / lock.LOCK_DIR / "lock-1-2").exists()


def test_shorter_record_replaces_a_longer_one(root, tmp_path):
    long = mk(tmp_path, "a-rather-long-folder-name-" * 4)
    lock.acquire(root, long).release()
    short = tmp_path / "s"
    os.rename(long, short)
    lk = lock.acquire(root, short)
    try:
        expected = (
            json.dumps({"path": os.path.realpath(short), "pid": os.getpid()}).encode() + b"\n"
        )
        assert lock_file(root, short).read_bytes() == expected
    finally:
        lk.release()


def test_record_is_durable_after_the_write(root, tmp_path, monkeypatch):
    x = mk(tmp_path, "x")
    seen = []
    real = lock.datafs.durable_fsync

    def spy(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            seen.append(os.pread(fd, 4096, 0))
        return real(fd)

    monkeypatch.setattr(lock.datafs, "durable_fsync", spy)
    lk = lock.acquire(root, x)
    try:
        expected = json.dumps({"path": os.path.realpath(x), "pid": os.getpid()}).encode() + b"\n"
        assert seen
        assert seen[-1] == expected
    finally:
        lk.release()


def test_own_lock_file_error_names_the_path(root, tmp_path):
    x = mk(tmp_path, "x")
    target = tmp_path / "tgt"
    target.write_text("t")
    lock_file(root, x).symlink_to(target)
    with pytest.raises(lock.LockError) as e:
        lock.acquire(root, x)
    assert str(e.value).startswith(f"lock file unusable: {lock_file(root, x)}: ")


def test_mutating_unset():
    assert cli.MUTATING.get() is False


def mode_of(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def restore_modes(root):
    """Make the lock folders and files usable again so that tmp_path can be cleaned up."""
    locks = root / "runs" / "locks"
    private = locks / "private"
    for d in (locks, private):
        if d.is_dir() and not d.is_symlink():
            os.chmod(d, 0o700)
    if private.is_dir():
        for f in os.listdir(private):
            if (private / f).is_file() and not (private / f).is_symlink():
                os.chmod(private / f, 0o600)


@pytest.mark.parametrize("mask", [0o177, 0o277, 0o477, 0o777], ids=oct)
def test_lock_ignores_a_strict_umask(root, tmp_path, mask):
    x, y = mk(tmp_path, "x", "y")
    try:
        old = os.umask(mask)
        try:
            lock.acquire(root, x).release()
        finally:
            os.umask(old)
        old = os.umask(0o022)
        try:
            lock.acquire(root, x).release()
            lock.acquire(root, y).release()
        finally:
            os.umask(old)
        assert mode_of(root / "runs" / "locks") == 0o700
        assert mode_of(root / "runs" / "locks" / "private") == 0o700
        assert mode_of(lock_file(root, x)) == 0o600
        assert mode_of(lock_file(root, y)) == 0o600
    finally:
        restore_modes(root)


@pytest.mark.parametrize("mode", [0o777, 0o701, 0o500], ids=oct)
@pytest.mark.parametrize("folder", ["locks", "private"])
def test_lock_dir_repairs_modes(root, folder, mode):
    lock.lock_dir(root)
    path = root / "runs" / "locks"
    if folder == "private":
        path = path / "private"
    try:
        os.chmod(path, mode)
        assert lock.lock_dir(root) == root / lock.LOCK_DIR
        assert mode_of(path) == 0o700
    finally:
        restore_modes(root)


def test_new_lock_folders_are_created_with_0700(root, monkeypatch):
    assert (root / "runs").is_dir()
    assert not (root / "runs" / "locks").exists()
    old = os.umask(0)
    try:
        with monkeypatch.context() as m:

            def no_chmod(*args, **kwargs):
                pytest.fail("lock_dir must not need chmod for new folders")

            m.setattr(lock.os, "chmod", no_chmod)
            lock.lock_dir(root)
        assert mode_of(root / "runs" / "locks") == 0o700
        assert mode_of(root / "runs" / "locks" / "private") == 0o700
    finally:
        os.umask(old)
        restore_modes(root)


@pytest.mark.parametrize("case", ["gone", "replaced"])
def test_lock_file_replaced_before_the_lock_is_busy(root, tmp_path, monkeypatch, case):
    x = mk(tmp_path, "x")
    lf = lock_file(root, x)
    old = tmp_path / "old"
    fds = spy_open_fd(monkeypatch, lf.name)
    real = fcntl.flock
    state = {"done": False}

    def wrapper(fd, op):
        if op & fcntl.LOCK_EX and not state["done"]:
            state["done"] = True
            os.rename(lf, old)
            if case == "replaced":
                os.close(os.open(lf, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600))
        return real(fd, op)

    with monkeypatch.context() as m:
        m.setattr(lock.fcntl, "flock", wrapper)
        with pytest.raises(lock.LockBusy) as e:
            lock.acquire(root, x)
    assert state["done"]
    assert e.value.other == f"unknown ({lf.name})"
    assert old.read_bytes() == b""
    assert len(fds) == 1
    assert_closed(fds[0])
    lock.acquire(root, x).release()


def test_other_lstat_error_after_the_lock_is_raised_and_closed(root, tmp_path, monkeypatch):
    x = mk(tmp_path, "x")
    lf = lock_file(root, x)
    fds = spy_open_fd(monkeypatch, lf.name)
    real_flock = fcntl.flock
    real_lstat = os.lstat
    state = {"locked": False}

    def flock(fd, op):
        out = real_flock(fd, op)
        if op & fcntl.LOCK_EX:
            state["locked"] = True
        return out

    def lstat(path, *args, **kw):
        if state["locked"] and str(path) == str(lf):
            raise PermissionError(13, "no")
        return real_lstat(path, *args, **kw)

    with monkeypatch.context() as m:
        m.setattr(lock.fcntl, "flock", flock)
        m.setattr(lock.os, "lstat", lstat)
        with pytest.raises(PermissionError) as e:
            lock.acquire(root, x)
    assert state["locked"]
    assert e.value.errno == 13
    assert len(fds) == 1
    assert_closed(fds[0])


def test_acquire_states_the_moved_lock_limit():
    doc = " ".join((lock.acquire.__doc__ or "").split())
    assert (
        "Limit: if a held lock file, or any folder it is in, is moved or deleted, "
        "a second run can take the same folder or one above or below it."
    ) in doc
