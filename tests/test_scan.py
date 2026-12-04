"""Tests for tidyfold.scan: raw inventory and anomaly check (S1)."""

import os
import stat
import sys
from pathlib import Path

import pytest
from subproc import child_env, run_group

from tidyfold import icloud, scan


def _folder(tmp_path: Path) -> Path:
    d = tmp_path / "t"
    d.mkdir()
    return d


def _by_name(entries):
    return {e.name: e for e in entries}


def test_inventory_kinds(tmp_path):
    d = _folder(tmp_path)
    (d / "a.txt").write_bytes(b"abc")
    (d / "d").mkdir()
    (d / "l").symlink_to(d / "d")
    os.mkfifo(d / "p")
    entries, vanished = scan.inventory(str(d))
    got = _by_name(entries)
    assert vanished == 0
    assert {n: (e.kind, e.size) for n, e in got.items()} == {
        "a.txt": ("file", 3),
        "d": ("dir", None),
        "l": ("link", None),
        "p": ("other", None),
    }


def test_inventory_never_follows_links(tmp_path):
    d = _folder(tmp_path)
    (tmp_path / "big").write_bytes(b"0123456789")
    (d / "l").symlink_to(tmp_path / "big")
    entries, _ = scan.inventory(str(d))
    assert [(e.kind, e.size) for e in entries] == [("link", None)]


_HOOK_CHILD = """
import os, sys
from pathlib import Path
from tidyfold import scan

target, file, mode = sys.argv[1], sys.argv[2], sys.argv[3]
under = os.path.realpath(target)

def hook(event, args):
    if event != "open":
        return
    p = args[0]
    if isinstance(p, int) or p is None:
        return
    real = os.path.realpath(os.fsdecode(p))
    if real == under or real.startswith(under + os.sep):
        raise RuntimeError("open under target")

sys.addaudithook(hook)
scan.inventory(target)
if mode == "control":
    Path(file).read_bytes()
"""


def test_inventory_opens_nothing(tmp_path):
    d = _folder(tmp_path)
    f = d / "a.txt"
    f.write_bytes(b"abc")
    os.mkfifo(d / "p")
    env = child_env()
    rc, _out, err = run_group([sys.executable, "-c", _HOOK_CHILD, str(d), str(f), "scan"], env=env)
    assert rc == 0, err
    rc, _out, err = run_group(
        [sys.executable, "-c", _HOOK_CHILD, str(d), str(f), "control"], env=env
    )
    assert rc != 0
    assert "open under target" in err


class _Seen:
    def __init__(self, cloud_ino):
        self.cloud_ino = cloud_ino
        self.calls = []

    def __call__(self, st):
        self.calls.append((st.st_ino, st.st_mode))
        return icloud.Status.CLOUD if st.st_ino == self.cloud_ino else icloud.Status.LOCAL


def test_inventory_cloud_from_lstat(tmp_path, monkeypatch):
    d = _folder(tmp_path)
    (d / "a").write_bytes(b"x")
    (d / "b").write_bytes(b"y")
    (tmp_path / "target").write_bytes(b"z")
    (d / "l").symlink_to(tmp_path / "target")
    seen = _Seen(os.lstat(d / "a").st_ino)
    monkeypatch.setattr(scan.icloud, "of_stat", seen)
    entries, _ = scan.inventory(str(d))
    assert {e.name: e.cloud for e in entries} == {"a": True, "b": False, "l": False}
    link_ino = os.lstat(d / "l").st_ino
    link_modes = [mode for ino, mode in seen.calls if ino == link_ino]
    assert [stat.S_IFMT(m) for m in link_modes] == [stat.S_IFLNK]


class _Entry:
    def __init__(self, real, error):
        self._real = real
        self._error = error

    def __getattr__(self, attr):
        return getattr(self._real, attr)

    def stat(self, *, follow_symlinks=True):
        if self._error is not None:
            raise self._error
        return self._real.stat(follow_symlinks=follow_symlinks)


class _Scandir:
    def __init__(self, real, errors):
        self._real = real
        self._errors = errors

    def __enter__(self):
        self._real.__enter__()
        return self

    def __exit__(self, *exc):
        return self._real.__exit__(*exc)

    def __iter__(self):
        for e in self._real:
            yield _Entry(e, self._errors.get(e.name))


def _patch_scandir(monkeypatch, target, errors):
    real_scandir = os.scandir

    def fake(path=".", *a, **k):
        if os.fspath(path) == str(target):
            return _Scandir(real_scandir(path), errors)
        return real_scandir(path, *a, **k)

    monkeypatch.setattr(scan.os, "scandir", fake)


def test_inventory_vanished_entry(tmp_path, monkeypatch):
    d = _folder(tmp_path)
    (d / "gone").write_bytes(b"x")
    (d / "kept").write_bytes(b"y")
    _patch_scandir(monkeypatch, d, {"gone": FileNotFoundError()})
    entries, vanished = scan.inventory(str(d))
    assert [e.name for e in entries] == ["kept"]
    assert vanished == 1
    monkeypatch.undo()
    (d / "locked").write_bytes(b"z")
    _patch_scandir(monkeypatch, d, {"locked": PermissionError()})
    with pytest.raises(PermissionError):
        scan.inventory(str(d))


def test_inventory_hidden(tmp_path):
    d = _folder(tmp_path)
    (d / ".x").write_bytes(b"")
    (d / "y").write_bytes(b"")
    entries, _ = scan.inventory(str(d))
    assert {e.name: e.hidden for e in entries} == {".x": True, "y": False}


@pytest.mark.skipif(sys.platform != "linux", reason="APFS refuses non-UTF-8 names")
def test_inventory_lone_surrogate(tmp_path):
    d = _folder(tmp_path)
    fd = os.open(os.fsencode(d) + b"/a\xff", os.O_WRONLY | os.O_CREAT, 0o600)
    os.close(fd)
    entries, _ = scan.inventory(str(d))
    assert [e.name for e in entries] == ["a" + chr(0xDCFF)]


@pytest.mark.parametrize("name", ["a" + chr(0x202E) + "b", "x" + chr(0x1D159)])
def test_anomalies_refused_chars(name):
    assert scan.anomalies(name) is True


@pytest.mark.parametrize("word", scan._IMPERATIVE)
def test_anomalies_keywords(word):
    assert scan.anomalies("Bitte " + word.upper() + ".pdf") is True


def test_anomalies_twins():
    assert scan.anomalies("Rechnung 2024.pdf") is False
    assert scan.anomalies("Anweisungen.pdf") is True
