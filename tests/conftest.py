"""Test isolation: per-test HOME/data dir, session snapshot of watched dirs."""

import os
import pwd
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

_STATE: dict[str, object] = {}


def watched_dirs() -> list[Path]:
    repo = Path(os.environ.get("TIDYFOLD_TEST_REPO_ROOT") or Path(__file__).resolve().parents[1])
    home = Path(os.environ.get("TIDYFOLD_TEST_REAL_HOME") or pwd.getpwuid(os.getuid()).pw_dir)
    return [repo / "data", repo / "runs", home / "tidyfold-data"]


def _snapshot(dirs: list[Path]) -> dict[str, dict[str, tuple[int, int]]]:
    snap: dict[str, dict[str, tuple[int, int]]] = {}
    for d in dirs:
        files: dict[str, tuple[int, int]] = {}
        if d.exists():
            for p in d.rglob("*"):
                if p.is_file() and p.name != ".gitkeep":
                    st = p.stat()
                    files[str(p.relative_to(d))] = (st.st_size, st.st_mtime_ns)
        snap[str(d)] = files
    return snap


def pytest_sessionstart(session):
    dirs = watched_dirs()
    _STATE["dirs"] = dirs
    _STATE["before"] = _snapshot(dirs)


def pytest_sessionfinish(session, exitstatus):
    before = _STATE.get("before")
    if before is None:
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
