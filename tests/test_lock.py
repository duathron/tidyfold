import errno
import fcntl
import json
import os
import signal
import stat
import subprocess
import sys
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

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


def pytest_generate_tests(metafunc):
    """Every test runs with both lock layers, or with the file layer only (marker file_layer)."""
    only_file = metafunc.definition.get_closest_marker("file_layer") is not None
    metafunc.parametrize("layers", ["file"] if only_file else ["both", "file"], indirect=True)


@pytest.fixture(autouse=True)
def layers(request, monkeypatch):
    """ "file": an old holder without folder locks, so the lock-file checks are reached."""
    if request.param == "file":
        monkeypatch.setattr(lock, "_hold_folders", lambda real, key: [])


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


def _odd_dir(path, tmp_path):
    path.mkdir()


def _odd_symlink(path, tmp_path):
    real = tmp_path / "real_file"
    real.write_text("{}")
    path.symlink_to(real)


def _odd_mode_000(path, tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root ignores file modes")
    path.write_text("{}")
    path.chmod(0)


@pytest.mark.parametrize(
    "make", [_odd_dir, _odd_symlink, _odd_mode_000], ids=["folder", "symlink", "mode-000"]
)
def test_odd_lock_entry_refuses(root, tmp_path, make):
    # known-open (A3e): an entry named like a lock file that is not a plain readable file
    # refuses every later run as unknown
    x, other = mk(tmp_path, "x", "other")
    lock.lock_dir(root)
    st = os.stat(other)
    make(root / lock.lock_name((st.st_dev, st.st_ino)), tmp_path)
    with pytest.raises(lock.LockBusy) as e:
        lock.acquire(root, x)
    assert e.value.other.startswith("unknown (lock-")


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


@pytest.mark.file_layer
@pytest.mark.parametrize("exc", [RuntimeError, KeyboardInterrupt])
def test_unexpected_exception_releases(root, tmp_path, monkeypatch, exc):
    p, child = mk(tmp_path, "p", "p/child")
    holder = lock.acquire(root, child)

    def boom(inner, outer):
        raise exc("boom")

    monkeypatch.setattr(lock.paths, "is_within", boom)
    with pytest.raises(exc):
        lock.acquire(root, p)
    assert is_free(lock_file(root, p))
    holder.release()


@pytest.mark.file_layer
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
        if path == "locks" and kw.get("dir_fd") is not None:
            os.symlink(elsewhere, path, dir_fd=kw["dir_fd"])
            raise FileExistsError(17, "exists")
        return real(path, *args, **kw)

    monkeypatch.setattr(lock.os, "mkdir", planting)
    with pytest.raises(lock.LockError) as e:
        lock.lock_dir(root)
    assert str(e.value).startswith(f"lock folder unusable: {locks}: ")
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


@pytest.mark.file_layer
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
                pytest.fail("lock_dir must not need fchmod for new folders")

            m.setattr(lock.os, "fchmod", no_chmod)
            lock.lock_dir(root)
        assert mode_of(root / "runs" / "locks") == 0o700
        assert mode_of(root / "runs" / "locks" / "private") == 0o700
    finally:
        os.umask(old)
        restore_modes(root)


@pytest.mark.parametrize("case", ["gone", "replaced"])
@pytest.mark.file_layer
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


@pytest.mark.file_layer
@pytest.mark.parametrize("site", ["flock", "fstat", "lstat"])
def test_interrupt_at_the_lock_file_closes_it(root, tmp_path, monkeypatch, site):
    x = mk(tmp_path, "x")
    lf = lock_file(root, x)
    fds = spy_open_fd(monkeypatch, lf.name)
    real_flock, real_fstat, real_lstat = fcntl.flock, os.fstat, os.lstat
    state = {"locked": False, "fired": 0}

    def flock(fd, op):
        if site == "flock" and fds and fd == fds[0]:
            state["fired"] += 1
            raise KeyboardInterrupt
        out = real_flock(fd, op)
        if op & fcntl.LOCK_EX:
            state["locked"] = True
        return out

    def fstat(fd):
        if site == "fstat" and state["locked"] and fds and fd == fds[0]:
            state["fired"] += 1
            raise KeyboardInterrupt
        return real_fstat(fd)

    def lstat(path, *args, **kw):
        if site == "lstat" and state["locked"] and str(path) == str(lf):
            state["fired"] += 1
            raise KeyboardInterrupt
        return real_lstat(path, *args, **kw)

    before = len(os.listdir("/dev/fd"))
    with monkeypatch.context() as m:
        m.setattr(lock.fcntl, "flock", flock)
        m.setattr(lock.os, "fstat", fstat)
        m.setattr(lock.os, "lstat", lstat)
        with pytest.raises(KeyboardInterrupt):
            lock.acquire(root, x)
    assert state["fired"] == 1
    assert len(fds) == 1
    assert_closed(fds[0])
    assert len(os.listdir("/dev/fd")) == before
    lock.acquire(root, x).release()
    assert len(os.listdir("/dev/fd")) == before


def test_acquire_states_the_folder_lock_limit():
    doc = " ".join((lock.acquire.__doc__ or "").split())
    assert "Limit: the folder locks hold only on this computer." in doc


def current_umask():
    value = os.umask(0)
    os.umask(value)
    return value


@pytest.mark.parametrize(
    "error", [OSError(errno.EIO, "io error"), KeyboardInterrupt()], ids=["eio", "interrupt"]
)
def test_interrupted_creation_leaves_a_usable_lock_file(root, tmp_path, monkeypatch, error):
    x, y = mk(tmp_path, "x", "y")
    real = lock.datafs.durable_fsync

    def failing(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            raise error
        return real(fd)

    try:
        old = os.umask(0o277)
        try:
            with monkeypatch.context() as m:
                m.setattr(lock.datafs, "durable_fsync", failing)
                expected = lock.LockError if isinstance(error, OSError) else KeyboardInterrupt
                with pytest.raises(expected):
                    lock.acquire(root, x)
            assert current_umask() == 0o277
        finally:
            os.umask(old)
        old = os.umask(0o022)
        try:
            lock.acquire(root, x).release()
            lock.acquire(root, y).release()
        finally:
            os.umask(old)
        assert mode_of(lock_file(root, x)) == 0o600
    finally:
        restore_modes(root)


@pytest.mark.parametrize("part", ["locks", "private"])
def test_lock_dir_never_follows_a_swapped_folder(root, tmp_path, monkeypatch, part):
    lock.lock_dir(root)
    elsewhere = mk(tmp_path, "elsewhere")
    os.chmod(elsewhere, 0o755)
    folder = root / "runs" / "locks"
    if part == "private":
        folder = folder / "private"
    real = os.open
    state = {"done": False}

    def swapping(path, flags, mode=0o777, *, dir_fd=None):
        if path == part and dir_fd is not None and not state["done"]:
            state["done"] = True
            os.rename(folder, tmp_path / "old")
            os.symlink(elsewhere, folder)
        return real(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(lock.os, "open", swapping)
    with pytest.raises(lock.LockError) as e:
        lock.lock_dir(root)
    assert state["done"]
    assert str(e.value).startswith("lock folder unusable: ")
    assert os.listdir(elsewhere) == []
    assert mode_of(elsewhere) == 0o755


@pytest.mark.parametrize("mask", [0o022, 0o277], ids=oct)
def test_umask_is_restored(root, tmp_path, mask):
    x, y = mk(tmp_path, "x", "y")
    other = tmp_path / "root2"
    ensure_data_root(other)
    (other / "runs" / "locks").write_text("f")
    try:
        old = os.umask(mask)
        try:
            lock.acquire(root, x).release()
            assert current_umask() == mask
            with pytest.raises(lock.LockError):
                lock.acquire(other, x)
            assert current_umask() == mask
            lock_file(root, y).symlink_to(tmp_path / "nowhere")
            with pytest.raises(lock.LockError):
                lock.acquire(root, y)
            assert current_umask() == mask
        finally:
            os.umask(old)
    finally:
        restore_modes(root)


@pytest.mark.parametrize("case", ["success", "error"])
def test_lock_dir_closes_its_fds(root, monkeypatch, case):
    if case == "error":
        (root / "runs" / "locks").mkdir()
        (root / "runs" / "locks" / "private").write_text("f")
    fds = []
    real = os.open

    def spy(path, flags, mode=0o777, *, dir_fd=None):
        fd = real(path, flags, mode, dir_fd=dir_fd)
        fds.append(fd)
        return fd

    with monkeypatch.context() as m:
        m.setattr(lock.os, "open", spy)
        if case == "error":
            with pytest.raises(lock.LockError):
                lock.lock_dir(root)
        else:
            lock.lock_dir(root)
    assert fds
    for fd in fds:
        assert_closed(fd)


@pytest.mark.parametrize("key", [(1, 2), (0, 0), (-5, 7), (-(2**31), 2**63)], ids=str)
def test_scan_pattern_accepts_every_lock_name(key):
    m = lock._NAME.fullmatch(lock.lock_name(key).name)
    assert m is not None
    assert (int(m.group(1)), int(m.group(2))) == key


class ShiftedDevice:
    """os with stat() results whose st_dev is shifted for paths below base."""

    def __init__(self, base, shift):
        self._base = str(base)
        self._shift = shift

    def __getattr__(self, name):
        return getattr(os, name)

    def stat(self, path, *args, **kw):
        r = os.stat(path, *args, **kw)
        if isinstance(path, (str, Path)) and (str(path) + "/").startswith(self._base + "/"):
            values = list(r)
            values[2] = r.st_dev + self._shift
            return os.stat_result(values)
        return r

    def fstat(self, fd):
        """The lock's own target fd is a folder: shift it like the path-based stat of the same one."""
        r = os.fstat(fd)
        if stat.S_ISDIR(r.st_mode):
            values = list(r)
            values[2] = r.st_dev + self._shift
            return os.stat_result(values)
        return r


@pytest.mark.parametrize("shift", [0, -(2**31)], ids=["normal", "negative"])
@pytest.mark.parametrize("case", ["child", "parent"])
@pytest.mark.file_layer
def test_negative_device_number_conflicts(root, tmp_path, monkeypatch, case, shift):
    parent, child = mk(tmp_path / "t", "p", "p/child")
    held_folder, wanted = (parent, child) if case == "child" else (child, parent)
    monkeypatch.setattr(lock, "os", ShiftedDevice(tmp_path / "t", shift))
    holder = lock.acquire(root, held_folder)
    try:
        with pytest.raises(lock.LockBusy):
            lock.acquire(root, wanted)
    finally:
        holder.release()


def test_lock_dir_repairs_the_opened_folder_not_its_path(root, tmp_path, monkeypatch):
    lock.lock_dir(root)
    private = root / lock.LOCK_DIR
    os.chmod(private, 0o755)
    elsewhere = mk(tmp_path, "elsewhere")
    os.chmod(elsewhere, 0o755)
    ino = os.lstat(private).st_ino
    old = tmp_path / "old"
    real_fstat = os.fstat
    state = {"done": False}

    class Proxy:
        def __getattr__(self, name):
            return getattr(os, name)

        def fstat(self, fd):
            r = real_fstat(fd)
            if not state["done"] and stat.S_ISDIR(r.st_mode) and r.st_ino == ino:
                state["done"] = True
                os.rename(private, old)
                private.symlink_to(elsewhere)
            return r

    monkeypatch.setattr(lock, "os", Proxy())
    lock.lock_dir(root)
    assert state["done"]
    assert mode_of(elsewhere) == 0o755
    assert os.listdir(elsewhere) == []
    assert mode_of(old) == 0o700


def test_lock_dir_refuses_a_data_root_that_is_a_file(tmp_path):
    other = tmp_path / "root-file"
    other.write_text("f")
    with pytest.raises(lock.LockError) as e:
        lock.lock_dir(other)
    assert str(e.value).startswith(f"lock folder unusable: {other}: ")


def test_lock_dir_closes_fd_zero(tmp_path):
    other = tmp_path / "root0"
    other.mkdir()
    (other / "runs").write_text("f")
    saved = os.dup(0)
    try:
        os.close(0)
        with pytest.raises(lock.LockError):
            lock.lock_dir(other)
        assert_closed(0)
    finally:
        os.dup2(saved, 0)
        os.close(saved)


# ------------------------------------------------------------------ A3f-1: per-user root


def fake_pw(monkeypatch, pw_dir):
    monkeypatch.setattr(lock.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir=pw_dir))


def mode_of_path(path):
    return stat.S_IMODE(os.stat(path).st_mode)


USER_ROOTS = [
    ("darwin", ("Library", "Application Support", "tidyfold")),
    ("linux", (".local", "state", "tidyfold")),
]


@pytest.mark.file_layer
@pytest.mark.real_home
@pytest.mark.parametrize(("platform", "parts"), USER_ROOTS, ids=["darwin", "linux"])
def test_user_root_from_user_database(tmp_path, monkeypatch, platform, parts):
    pw = tmp_path / "pw"
    pw.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    fake_pw(monkeypatch, str(pw))
    monkeypatch.setenv("HOME", str(elsewhere))
    monkeypatch.setattr(sys, "platform", platform)
    got = lock.user_root()
    assert got == pw.joinpath(*parts)
    assert got.is_dir()
    assert os.listdir(elsewhere) == []
    for i in range(1, len(parts) + 1):
        assert mode_of_path(pw.joinpath(*parts[:i])) == 0o700


@pytest.mark.file_layer
@pytest.mark.real_home
@pytest.mark.parametrize("pw_dir", ["", "relative/home"], ids=["empty", "relative"])
def test_user_root_refuses_bad_home(monkeypatch, pw_dir):
    fake_pw(monkeypatch, pw_dir)
    with pytest.raises(lock.LockError, match="no home folder"):
        lock.user_root()


@pytest.mark.file_layer
@pytest.mark.real_home
def test_user_root_refuses_unknown_user(monkeypatch):
    def gone(uid):
        raise KeyError(uid)

    monkeypatch.setattr(lock.pwd, "getpwuid", gone)
    with pytest.raises(lock.LockError, match="no home folder"):
        lock.user_root()


@pytest.mark.file_layer
@pytest.mark.real_home
def test_user_root_refuses_other_platform(tmp_path, monkeypatch):
    pw = tmp_path / "pw"
    pw.mkdir()
    fake_pw(monkeypatch, str(pw))
    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(lock.LockError, match="unsupported platform"):
        lock.user_root()
    assert os.listdir(pw) == []


@pytest.mark.file_layer
@pytest.mark.real_home
def test_user_root_leaves_existing_parts_alone(tmp_path, monkeypatch):
    pw = tmp_path / "pw"
    (pw / ".local" / "state").mkdir(parents=True)
    os.chmod(pw / ".local", 0o755)
    os.chmod(pw / ".local" / "state", 0o755)
    fake_pw(monkeypatch, str(pw))
    monkeypatch.setattr(sys, "platform", "linux")
    got = lock.user_root()
    assert mode_of_path(pw / ".local") == 0o755
    assert mode_of_path(pw / ".local" / "state") == 0o755
    assert mode_of_path(got) == 0o700


def fd_count():
    return len(os.listdir("/dev/fd"))


def test_release_closes_every_fd(root, tmp_path):
    x = mk(tmp_path, "x")
    base = fd_count()
    lk = lock.acquire(root, x)
    target_fd = lk._target_fd
    st = os.fstat(target_fd)
    assert (st.st_dev, st.st_ino) == lk.key
    assert fd_count() > base
    lk.release()
    with pytest.raises(OSError) as e:
        os.fstat(target_fd)
    assert e.value.errno == errno.EBADF
    assert fd_count() == base
    lock.acquire(root, x).release()
