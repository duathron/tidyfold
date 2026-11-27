"""Packaging contract tests: stdlib-only wheel, version source, timeout plugin."""

import subprocess
import sys
import tomllib
import zipfile
from pathlib import Path

import pytest

import tidyfold

ROOT = Path(__file__).resolve().parent.parent


def _project() -> dict:
    with (ROOT / "pyproject.toml").open("rb") as fh:
        return tomllib.load(fh)["project"]


def _build_wheel(out_dir: Path) -> Path:
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(out_dir)],
        cwd=ROOT,
        check=True,
        capture_output=True,
        timeout=120,
    )
    wheels = list(out_dir.glob("*.whl"))
    assert len(wheels) == 1, wheels
    return wheels[0]


def test_requires_python():
    project = _project()
    assert project["requires-python"] == ">=3.12"
    assert "dynamic" not in project or "dependencies" not in project["dynamic"]
    assert "optional-dependencies" not in project


def test_entry_point_is_run():
    assert _project()["scripts"]["tidyfold"] == "tidyfold.cli:run"


def test_version_matches_pyproject():
    assert tidyfold.__version__ == _project()["version"]


def test_wheel_has_no_requires_dist(tmp_path):
    wheel = _build_wheel(tmp_path)
    with zipfile.ZipFile(wheel) as zf:
        metas = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
        assert len(metas) == 1, metas
        text = zf.read(metas[0]).decode("utf-8")
    assert "Name: tidyfold" in text
    offenders = [ln for ln in text.splitlines() if ln.startswith("Requires-Dist:")]
    assert offenders == []


def test_installed_wheel_version(tmp_path):
    wheel = _build_wheel(tmp_path)
    version = _project()["version"]
    venv = tmp_path / "v"
    subprocess.run(
        ["uv", "venv", "--python", sys.executable, str(venv)],
        check=True,
        capture_output=True,
        timeout=120,
    )
    subprocess.run(
        ["uv", "pip", "install", "--python", str(venv / "bin" / "python"), str(wheel)],
        check=True,
        capture_output=True,
        timeout=120,
    )
    for argv in (
        [str(venv / "bin" / "python"), "-m", "tidyfold", "--version"],
        [str(venv / "bin" / "tidyfold"), "--version"],
    ):
        res = subprocess.run(
            argv, check=False, cwd=tmp_path, capture_output=True, text=True, timeout=60
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == f"tidyfold {version}"

    # Null variant: empty venv must not know tidyfold.
    empty = tmp_path / "e"
    subprocess.run(
        ["uv", "venv", "--python", sys.executable, str(empty)],
        check=True,
        capture_output=True,
        timeout=120,
    )
    res = subprocess.run(
        [str(empty / "bin" / "python"), "-m", "tidyfold", "--version"],
        check=False,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert res.returncode != 0
    assert not (empty / "bin" / "tidyfold").exists()


def test_timeout_plugin_active(pytestconfig: pytest.Config):
    assert pytestconfig.pluginmanager.hasplugin("timeout")
    assert pytestconfig.getini("timeout") == "60"
