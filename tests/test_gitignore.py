"""Tested ignore rules for user data directories."""

import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def check_ignore(rel: str) -> bool:
    proc = subprocess.run(
        ["git", "check-ignore", "-q", "--no-index", rel],
        check=False,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    raise AssertionError(f"git check-ignore rc={proc.returncode}: {proc.stderr}")


def test_data_and_runs_contents_ignored():
    for rel in ("data/config.json", "data/sub/x.tsv", "runs/2026-11-25-abc/run.json"):
        assert check_ignore(rel), rel


def test_gitkeep_tracked():
    for rel in ("data/.gitkeep", "runs/.gitkeep"):
        assert not check_ignore(rel), rel
    proc = subprocess.run(
        ["git", "ls-files", "data/.gitkeep", "runs/.gitkeep"],
        check=False,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.stdout.split() == ["data/.gitkeep", "runs/.gitkeep"]


def test_null_control_source_not_ignored():
    assert not check_ignore("src/tidyfold/__init__.py")


def test_os_and_build_noise_ignored():
    for rel in (".DS_Store", "sub/.DS_Store", "x.egg-info/PKG-INFO", "build/lib/x", ".env"):
        assert check_ignore(rel), rel
