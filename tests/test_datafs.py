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
    p = datafs.atomic_write(root, PurePosixPath("data/f"), b"hello")
    assert p == root / "data" / "f"
    assert p.read_bytes() == b"hello"
    assert mode(p) == 0o600
    assert os.listdir(root / "data") == ["f"]
    datafs.atomic_write(root, PurePosixPath("data/f"), b"again")
    assert p.read_bytes() == b"again"
    assert os.listdir(root / "data") == ["f"]


def test_atomic_write_failure_keeps_original(root, monkeypatch):
    p = datafs.atomic_write(root, PurePosixPath("runs/f"), b"orig")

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
