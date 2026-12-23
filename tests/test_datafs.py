import errno
import os
import stat
import time
from pathlib import Path, PurePosixPath

import pytest

from tidyfold import datafs
from tidyfold.paths import UnsafeDataRoot, ensure_data_root


@pytest.fixture
def root(tmp_path):
    r = tmp_path / "root"
    ensure_data_root(r)
    return r


def mode(p):
    return stat.S_IMODE(os.lstat(p).st_mode)


@pytest.mark.parametrize("rel", ["../x", "/abs", "other/x", "data/../runs/x", "data"])
def test_atomic_write_bad_rel(root, rel):
    (root / "other").mkdir()
    with pytest.raises(ValueError):
        datafs.atomic_write(root, PurePosixPath(rel), b"x")


def test_atomic_write_symlinked_component(root, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (root / "data" / "link").symlink_to(elsewhere)
    with pytest.raises(ValueError):
        datafs.atomic_write(root, PurePosixPath("data/link/f"), b"x")
    assert not (elsewhere / "f").exists()


def test_atomic_write_symlinked_data_dir(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    (tmp_path / "e").mkdir()
    (r / "data").symlink_to(tmp_path / "e")
    with pytest.raises(ValueError):
        datafs.atomic_write(r, PurePosixPath("data/f"), b"x")


def test_atomic_write_final_symlink(root, tmp_path):
    (tmp_path / "t").write_text("t")
    (root / "data" / "f").symlink_to(tmp_path / "t")
    with pytest.raises(ValueError):
        datafs.atomic_write(root, PurePosixPath("data/f"), b"x")
    assert (tmp_path / "t").read_text() == "t"


def test_atomic_write_ok(root):
    w = datafs.atomic_write(root, PurePosixPath("data/f"), b"hello")
    p = w.path
    assert p == root / "data" / "f"
    assert p.read_bytes() == b"hello"
    assert mode(p) == 0o600
    assert os.listdir(root / "data") == ["f"]
    datafs.atomic_write(root, PurePosixPath("data/f"), b"again")
    assert p.read_bytes() == b"again"
    assert os.listdir(root / "data") == ["f"]


def test_atomic_write_failure_keeps_original(root, monkeypatch):
    p = datafs.atomic_write(root, PurePosixPath("runs/f"), b"orig").path

    def boom(*a, **k):
        raise OSError("boom")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="boom"):
        datafs.atomic_write(root, PurePosixPath("runs/f"), b"new")
    assert p.read_bytes() == b"orig"
    assert os.listdir(root / "runs") == ["f"]


def test_fsync_order(root, monkeypatch):
    calls = []
    orig = datafs.durable_fsync

    def spy(fd):
        m = os.fstat(fd).st_mode
        calls.append("file" if stat.S_ISREG(m) else "dir" if stat.S_ISDIR(m) else "other")
        orig(fd)

    monkeypatch.setattr(datafs, "durable_fsync", spy)
    datafs.atomic_write(root, PurePosixPath("data/f"), b"x")
    assert calls == ["file", "dir"]


def test_atomic_write_identity(root):
    w = datafs.atomic_write(root, PurePosixPath("data/f"), b"hello")
    st = os.stat(w.path)
    assert w.identity == (st.st_dev, st.st_ino)
    w2 = datafs.atomic_write(root, PurePosixPath("data/f"), b"again")
    st2 = os.stat(w2.path)
    assert w2.identity == (st2.st_dev, st2.st_ino)


def test_atomic_write_identity_from_temp_fd(root, monkeypatch):
    """Identity is taken from the temp file before replace, not by a later path lookup."""
    rel = PurePosixPath("data/f")
    real_replace = os.replace
    seen = {}

    def swap(src, dst):
        st = os.stat(src)
        seen["id"] = (st.st_dev, st.st_ino)
        real_replace(src, dst)

    monkeypatch.setattr(datafs.os, "replace", swap)
    w = datafs.atomic_write(root, rel, b"x")
    assert w.identity == seen["id"]


def test_move_aside_rejects(root, tmp_path):
    (root / "data" / "d").mkdir()
    with pytest.raises(ValueError):
        datafs.move_aside(root, PurePosixPath("data/d"), "bad")
    (tmp_path / "t").write_text("t")
    (root / "data" / "l").symlink_to(tmp_path / "t")
    with pytest.raises(ValueError):
        datafs.move_aside(root, PurePosixPath("data/l"), "bad")
    (root / "x").write_text("x")
    with pytest.raises(ValueError):
        datafs.move_aside(root, PurePosixPath("x"), "bad")
    with pytest.raises(ValueError):
        datafs.move_aside(root, PurePosixPath("data/missing"), "bad")


def test_move_aside_ok(root):
    datafs.atomic_write(root, PurePosixPath("data/f"), b"payload")
    new = datafs.move_aside(root, PurePosixPath("data/f"), "corrupt")
    assert not (root / "data" / "f").exists()
    assert new.read_bytes() == b"payload"
    assert "corrupt" in new.name and str(os.getpid()) in new.name


def test_move_aside_never_clobbers(root, monkeypatch):
    monkeypatch.setattr(time, "time_ns", lambda: 42)
    rel = PurePosixPath("data/f")
    datafs.atomic_write(root, rel, b"A")
    first = datafs.move_aside(root, rel, "s")
    datafs.atomic_write(root, rel, b"B")
    with pytest.raises(FileExistsError):
        datafs.move_aside(root, rel, "s")
    assert (root / "data" / "f").read_bytes() == b"B"
    assert first.read_bytes() == b"A"


def test_ensure_data_root_symlink(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    (tmp_path / "e").mkdir()
    (r / "data").symlink_to(tmp_path / "e")
    with pytest.raises(UnsafeDataRoot, match="not a directory"):
        ensure_data_root(r)


def test_ensure_data_root_file(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    (r / "runs").write_text("x")
    with pytest.raises(UnsafeDataRoot, match="not a directory"):
        ensure_data_root(r)


def test_ensure_data_root_modes_fresh(tmp_path):
    old = os.umask(0o022)
    try:
        r = ensure_data_root(tmp_path / "fresh")
    finally:
        os.umask(old)
    assert isinstance(r, Path)
    assert mode(r) == 0o700
    assert mode(r / "data") == 0o700
    assert mode(r / "runs") == 0o700


def test_ensure_data_root_tightens(tmp_path):
    r = tmp_path / "r"
    (r / "data").mkdir(parents=True)
    os.chmod(r / "data", 0o755)
    os.chmod(r, 0o755)
    ensure_data_root(r)
    assert mode(r / "data") == 0o700
    assert mode(r / "runs") == 0o700
    assert mode(r) == 0o755


# ---- append / read ----


def _mk(root, name="data/f", data=b"old"):
    return datafs.atomic_write(root, PurePosixPath(name), data).path


def test_append_ok(root):
    p = _mk(root)
    ident = datafs.append(root, PurePosixPath("data/f"), b"new")
    assert p.read_bytes() == b"oldnew"
    st = os.stat(p)
    assert ident == (st.st_dev, st.st_ino)


def test_append_missing(root):
    with pytest.raises(FileNotFoundError):
        datafs.append(root, PurePosixPath("data/f"), b"x")
    assert not (root / "data" / "f").exists()


def test_append_symlink_path(root, tmp_path):
    (tmp_path / "t").write_text("t")
    (root / "data" / "f").symlink_to(tmp_path / "t")
    with pytest.raises(ValueError):
        datafs.append(root, PurePosixPath("data/f"), b"x")
    assert (tmp_path / "t").read_text() == "t"


def test_symlinked_parent(root, tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "f").write_bytes(b"a")
    (root / "runs" / "x").symlink_to(real)
    with pytest.raises(ValueError):
        datafs.append(root, PurePosixPath("runs/x/f"), b"b")
    with pytest.raises(ValueError):
        datafs.read(root, PurePosixPath("runs/x/f"))
    assert (real / "f").read_bytes() == b"a"


@pytest.mark.timeout(5)
def test_fifo_append_read(root):
    fifo = root / "data" / "p"
    os.mkfifo(fifo)
    with pytest.raises(ValueError):
        datafs.append(root, PurePosixPath("data/p"), b"x")
    with pytest.raises(ValueError):
        datafs.read(root, PurePosixPath("data/p"))


@pytest.mark.timeout(5)
def test_fifo_append_with_reader(root):
    fifo = root / "data" / "p"
    os.mkfifo(fifo)
    rfd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(ValueError):
            datafs.append(root, PurePosixPath("data/p"), b"x")
    finally:
        os.close(rfd)


def test_directory_at_path(root):
    (root / "data" / "d").mkdir()
    with pytest.raises(ValueError):
        datafs.append(root, PurePosixPath("data/d"), b"x")
    with pytest.raises(ValueError):
        datafs.read(root, PurePosixPath("data/d"))


@pytest.mark.parametrize("rel", ["../x", "/abs", "other/x", "data/../runs/x", "data"])
def test_append_read_bad_rel(root, rel):
    with pytest.raises(ValueError):
        datafs.append(root, PurePosixPath(rel), b"x")
    with pytest.raises(ValueError):
        datafs.read(root, PurePosixPath(rel))


def test_append_fsync_after_write(root, monkeypatch):
    p = _mk(root)
    seen = []
    monkeypatch.setattr(datafs, "durable_fsync", lambda fd: seen.append(p.read_bytes()))
    datafs.append(root, PurePosixPath("data/f"), b"new")
    assert seen == [b"oldnew"]


def test_append_short_write(root, monkeypatch):
    p = _mk(root)
    real = os.write
    monkeypatch.setattr(datafs.os, "write", lambda fd, b: real(fd, bytes(b[:3])))
    datafs.append(root, PurePosixPath("data/f"), b"0123456789")
    assert p.read_bytes() == b"old0123456789"


def test_append_expect(root):
    p = _mk(root)
    st = os.stat(p)
    datafs.append(root, PurePosixPath("data/f"), b"1", expect=(st.st_dev, st.st_ino))
    with pytest.raises(ValueError):
        datafs.append(root, PurePosixPath("data/f"), b"2", expect=(0, 0))
    assert p.read_bytes() == b"old1"


def test_read_cases(root):
    assert datafs.read(root, PurePosixPath("data/f")) is None
    assert datafs.read(root, PurePosixPath("runs/never/x.jsonl")) is None
    p = _mk(root)
    st = os.stat(p)
    assert datafs.read(root, PurePosixPath("data/f")) == (b"old", (st.st_dev, st.st_ino))


def test_append_identity_changed_class(root):
    _mk(root)
    with pytest.raises(datafs.IdentityChanged):
        datafs.append(root, PurePosixPath("data/f"), b"2", expect=(0, 0))
    assert issubclass(datafs.IdentityChanged, ValueError)


def test_append_hard_linked_refused(root, tmp_path):
    p = _mk(root)
    os.link(p, tmp_path / "other")
    with pytest.raises(datafs.HardLinked):
        datafs.append(root, PurePosixPath("data/f"), b"x")
    assert p.read_bytes() == b"old"
    assert issubclass(datafs.HardLinked, ValueError)


def _partial_write(monkeypatch):
    real = os.write
    state = {"n": 0}

    def w(fd, b):
        state["n"] += 1
        if state["n"] == 1:
            return real(fd, bytes(b[:5]))
        raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr(datafs.os, "write", w)


def test_append_partial_write_truncated(root, monkeypatch):
    p = _mk(root)
    _partial_write(monkeypatch)
    with pytest.raises(OSError) as ei:
        datafs.append(root, PurePosixPath("data/f"), b"0123456789")
    assert ei.value.errno == errno.ENOSPC
    assert p.read_bytes() == b"old"


def test_append_fsync_failure_truncated(root, monkeypatch):
    p = _mk(root)
    calls = []

    def boom(fd):
        calls.append(1)
        if len(calls) == 1:
            raise OSError(errno.EIO, "fsync")

    monkeypatch.setattr(datafs, "durable_fsync", boom)
    with pytest.raises(OSError) as ei:
        datafs.append(root, PurePosixPath("data/f"), b"new")
    assert ei.value.errno == errno.EIO
    assert p.read_bytes() == b"old"
    assert len(calls) == 2  # truncate is made durable


def test_append_truncate_failure_keeps_original_error(root, monkeypatch):
    _mk(root)
    _partial_write(monkeypatch)

    def bad(fd, n):
        raise OSError(errno.EIO, "trunc")

    monkeypatch.setattr(datafs.os, "ftruncate", bad)
    with pytest.raises(OSError) as ei:
        datafs.append(root, PurePosixPath("data/f"), b"0123456789")
    assert ei.value.errno == errno.ENOSPC


def test_append_truncates_only_own_bytes(root, monkeypatch):
    p = _mk(root, data=b"0123456789")
    _partial_write(monkeypatch)
    with pytest.raises(OSError):
        datafs.append(root, PurePosixPath("data/f"), b"abcdefghij")
    assert p.read_bytes() == b"0123456789"


# --- open_fd ---------------------------------------------------------------

LOCK = PurePosixPath("runs/lock-1-2")


def test_open_fd_create(root):
    fd = datafs.open_fd(root, LOCK, create=True)
    try:
        st = os.fstat(fd)
        assert stat.S_ISREG(st.st_mode)
        assert stat.S_IMODE(st.st_mode) == 0o600
    finally:
        os.close(fd)


def test_open_fd_existing_same_inode(root):
    fd1 = datafs.open_fd(root, LOCK, create=True)
    fd2 = datafs.open_fd(root, LOCK, create=False)
    try:
        a, b = os.fstat(fd1), os.fstat(fd2)
        assert (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)
    finally:
        os.close(fd1)
        os.close(fd2)


def test_open_fd_missing_no_create(root):
    with pytest.raises(FileNotFoundError):
        datafs.open_fd(root, LOCK, create=False)
    assert not (root / LOCK).exists()


def test_open_fd_symlink(root, tmp_path):
    target = tmp_path / "t"
    target.write_text("t")
    (root / LOCK).symlink_to(target)
    with pytest.raises(ValueError):
        datafs.open_fd(root, LOCK, create=True)
    assert target.read_text() == "t"


@pytest.mark.timeout(5)
def test_open_fd_fifo(root):
    os.mkfifo(root / LOCK)
    with pytest.raises(ValueError):
        datafs.open_fd(root, LOCK, create=False)


def test_open_fd_directory(root):
    (root / LOCK).mkdir()
    with pytest.raises(ValueError):
        datafs.open_fd(root, LOCK, create=False)


def test_open_fd_hard_link(root, tmp_path):
    other = tmp_path / "other"
    other.write_text("x")
    os.link(other, root / LOCK)
    with pytest.raises(datafs.HardLinked):
        datafs.open_fd(root, LOCK, create=True)


@pytest.mark.parametrize("rel", ["../x", "/abs", "other/x", "data"])
def test_open_fd_bad_rel(root, rel):
    with pytest.raises(ValueError):
        datafs.open_fd(root, PurePosixPath(rel), create=True)


def test_open_fd_fsyncs_dir_on_create_only(root, monkeypatch):
    seen = []
    real = datafs.durable_fsync

    def spy(fd):
        seen.append(stat.S_ISDIR(os.fstat(fd).st_mode))
        real(fd)

    monkeypatch.setattr(datafs, "durable_fsync", spy)
    os.close(datafs.open_fd(root, LOCK, create=True))
    assert seen == [True]
    os.close(datafs.open_fd(root, LOCK, create=True))
    assert seen == [True]


# ---- create_new

NEW = PurePosixPath("data/f")


def test_create_new_writes_one_private_file(root):
    w = datafs.create_new(root, NEW, b"hello")
    st = os.stat(w.path)
    assert w.path == root / "data" / "f"
    assert w.path.read_bytes() == b"hello"
    assert (mode(w.path), st.st_nlink) == (0o600, 1)
    assert w.identity == (st.st_dev, st.st_ino)
    assert os.listdir(root / "data") == ["f"]


@pytest.mark.parametrize("kind", ["file", "empty", "dir", "link", "dangling"])
def test_create_new_never_replaces(root, tmp_path, kind):
    p = root / "data" / "f"
    (tmp_path / "t").write_text("t")
    if kind in ("file", "empty"):
        p.write_text("mine" if kind == "file" else "")
    elif kind == "dir":
        p.mkdir()
    else:
        p.symlink_to(tmp_path / ("t" if kind == "link" else "nowhere"))
    before = os.lstat(p)
    with pytest.raises(FileExistsError):
        datafs.create_new(root, NEW, b"new")
    after = os.lstat(p)
    assert (before.st_ino, before.st_size) == (after.st_ino, after.st_size)
    assert (tmp_path / "t").read_text() == "t"
    assert not (tmp_path / "nowhere").exists()
    assert os.listdir(root / "data") == ["f"]


def test_create_new_file_appearing_before_the_last_step_stays(root, monkeypatch):
    real = os.link

    def appear(src, dst):
        Path(dst).write_bytes(b"theirs")
        real(src, dst)

    monkeypatch.setattr(datafs.os, "link", appear)
    with pytest.raises(FileExistsError):
        datafs.create_new(root, NEW, b"new")
    assert (root / "data" / "f").read_bytes() == b"theirs"
    assert os.listdir(root / "data") == ["f"]


@pytest.mark.parametrize("step", ["durable_fsync", "link"])
def test_create_new_failure_leaves_nothing(root, monkeypatch, step):
    def boom(*a, **k):
        raise OSError("boom")

    monkeypatch.setattr(datafs if step == "durable_fsync" else datafs.os, step, boom)
    with pytest.raises(OSError, match="boom"):
        datafs.create_new(root, NEW, b"new")
    assert os.listdir(root / "data") == []


def test_create_new_fsync_order(root, monkeypatch):
    calls = []
    orig = datafs.durable_fsync

    def spy(fd):
        st = os.fstat(fd)
        if stat.S_ISREG(st.st_mode):
            calls.append("file")
        else:
            calls.append(("dir", os.listdir(root / "data")))
        orig(fd)

    monkeypatch.setattr(datafs, "durable_fsync", spy)
    datafs.create_new(root, NEW, b"x")
    assert calls == ["file", ("dir", ["f"])]


@pytest.mark.parametrize("rel", ["x/f", "data/../f", "data"])
def test_create_new_bad_rel(root, rel):
    (root / "x").mkdir()
    with pytest.raises(ValueError):
        datafs.create_new(root, PurePosixPath(rel), b"x")
    assert not (root / "x" / "f").exists()
    assert not (root / "f").exists()
