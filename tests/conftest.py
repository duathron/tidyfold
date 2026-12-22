"""Test isolation: per-test HOME/data dir, session snapshot of watched dirs."""

import os
import pwd
import stat
from pathlib import Path

import pytest
from jsontrap import make_trap

pytest_plugins = ["pytester"]

_STATE: dict[str, object] = {}


def watched_dirs() -> list[Path]:
    repo = Path(os.environ.get("TIDYFOLD_TEST_REPO_ROOT") or Path(__file__).resolve().parents[1])
    home = Path(os.environ.get("TIDYFOLD_TEST_REAL_HOME") or pwd.getpwuid(os.getuid()).pw_dir)
    return [
        repo / "data",
        repo / "runs",
        home / "tidyfold-data",
        home / "Library" / "Application Support" / "tidyfold",
        home / ".local" / "state" / "tidyfold",
    ]


Entry = tuple[str, int, int, str | None]


def _snapshot(dirs: list[Path]) -> dict[str, dict[str, Entry]]:
    """Every entry (files, dirs incl. empty, symlinks incl. broken) via walk + lstat."""
    snap: dict[str, dict[str, Entry]] = {}
    for d in dirs:
        entries: dict[str, Entry] = {}
        if d.is_dir():
            for root, dirnames, filenames in os.walk(d):
                for name in dirnames + filenames:
                    if name == ".gitkeep":
                        continue
                    p = os.path.join(root, name)
                    st = os.lstat(p)
                    if stat.S_ISLNK(st.st_mode):
                        kind, link = "link", os.readlink(p)
                    else:
                        kind = "dir" if stat.S_ISDIR(st.st_mode) else "file"
                        link = None
                    entries[os.path.relpath(p, d)] = (kind, st.st_size, st.st_mtime_ns, link)
        snap[str(d)] = entries
    return snap


def pytest_sessionstart(session):
    dirs = watched_dirs()
    _STATE["dirs"] = dirs
    _STATE["before"] = _snapshot(dirs)


def pytest_sessionfinish(session, exitstatus):
    before = _STATE.get("before")
    if before is None:
        print("isolation: no start snapshot")
        session.exitstatus = 1
        return
    after = _snapshot(_STATE["dirs"])
    for d, files in before.items():
        if after[d] != files:
            print(f"isolation: watched dir changed: {d}")
            session.exitstatus = 1


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    home = tmp_path / "home"
    data = tmp_path / "data"
    home.mkdir()
    data.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TIDYFOLD_DATA_DIR", str(data))


@pytest.fixture(autouse=True)
def _lock_home(request, tmp_path, monkeypatch, _isolate):
    """`lock._home` is the one reader of the user database: it answers with the per-test HOME.

    Opt-out: marker `real_home` (the test fakes `pwd.getpwuid` itself).
    """
    if request.node.get_closest_marker("real_home") is not None:
        return
    from tidyfold import lock

    home = str(tmp_path / "home")
    monkeypatch.setattr(lock, "_home", lambda: home)


@pytest.fixture
def file_layer_only(monkeypatch):
    """Runs the lock-file layer alone, so folder locks cannot refuse first."""
    from tidyfold import lock

    monkeypatch.setattr(lock, "_hold_folders", lambda real, key: [])


@pytest.fixture(autouse=True, scope="session")
def _json_trap():
    import json.decoder

    import jsontrap

    import tidyfold

    src_dir = Path(tidyfold.__file__).resolve().parent
    real = json.decoder.JSONDecoder.raw_decode
    jsontrap.SESSION_SRC_DIR = src_dir
    jsontrap.ORIGINAL_RAW_DECODE = real
    json.decoder.JSONDecoder.raw_decode = make_trap(real, src_dir)
    yield
    json.decoder.JSONDecoder.raw_decode = real
