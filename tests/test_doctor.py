"""`doctor`: checks only, one entry per check, a failing check never hides the others."""

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from tidyfold import backend, cli, doctor, plan

ALL = [
    "platform",
    "python",
    "data_folder",
    "settings",
    "categories",
    "ollama",
    "port",
    "ollama_version",
    "model",
    "calibration",
]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A healthy install: data folder with a list, an Ollama that answers, a folder to sort."""
    state = SimpleNamespace(
        version=("ok", {"version": "99.0.0"}),
        models=[{"name": "pplx-decider:latest", "size": 1, "capabilities": ["decision"]}],
        data=tmp_path / "data",
        folder=tmp_path / "target",
    )
    state.folder.mkdir()

    def get(spec, path, timeout):
        if path == "/api/version":
            return state.version
        assert path == "/api/tags"
        if state.version[0] != "ok":
            return (state.version[0], None)
        return ("ok", {"models": state.models})

    def no_process(*args, **kwargs):
        raise AssertionError("doctor must not start a process")

    monkeypatch.setattr(backend, "_get", get)
    monkeypatch.setattr(backend, "find_program", lambda: sys.executable)  # not this machine's
    monkeypatch.setattr(subprocess.Popen, "__init__", no_process)
    # pytest's folders lie in a system folder on macOS; the test folder is the user's temp folder
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    return state


def put_list(data: Path, text: str | None = None) -> None:
    (data / "data").mkdir(exist_ok=True)
    if text is None:
        text = (Path(doctor.__file__).parent / "categories_en.json").read_text(encoding="utf-8")
    (data / "data" / "categories.json").write_text(text, encoding="utf-8")


def run(capfd, *argv: str) -> tuple[int, dict, dict]:
    rc = cli.main(["doctor", *argv])
    out = json.loads(capfd.readouterr().out)
    checks = {c["id"]: c for c in out["checks"]}
    assert len(checks) == len(out["checks"])
    assert all(set(c) == {"id", "ok", "text"} and c["text"] for c in out["checks"])
    return rc, out, checks


def failed(checks: dict) -> list[str]:
    return [i for i, c in checks.items() if c["ok"] is False]


def tree(root: Path) -> list[tuple]:
    return sorted(
        (str(p), p.lstat().st_mode, p.lstat().st_size, p.lstat().st_mtime_ns)
        for p in root.rglob("*")
    )


def test_healthy(env, capfd):
    put_list(env.data)
    rc, out, checks = run(capfd)
    assert (rc, out["ok"]) == (0, True)
    assert list(checks) == ALL
    assert failed(checks) == []
    assert checks["calibration"]["ok"] is None
    assert "not calibrated" in checks["calibration"]["text"]


def test_folder_ok_and_nothing_written(env, capfd, tmp_path):
    put_list(env.data)
    (env.folder / "a.txt").write_text("x")
    before = tree(tmp_path)
    rc, out, checks = run(capfd, str(env.folder))
    assert (rc, out["ok"]) == (0, True)
    assert list(checks) == [*ALL, "folder"]
    assert checks["folder"]["ok"] is True
    assert tree(tmp_path) == before


def test_missing_data_folder_is_not_created(env, capfd, tmp_path, monkeypatch):
    fresh = tmp_path / "fresh" / "deeper"
    monkeypatch.setenv("TIDYFOLD_DATA_DIR", str(fresh))
    rc, out, checks = run(capfd)
    assert (rc, out["ok"]) == (1, False)
    assert failed(checks) == ["categories"]
    assert "categories --init" in checks["categories"]["text"]
    assert not (tmp_path / "fresh").exists()


@pytest.mark.parametrize("make", ["relative", "file", "readonly", "data_is_file", "runs_is_link"])
def test_unusable_data_folder(env, capfd, tmp_path, monkeypatch, make):
    root = tmp_path / "other"
    if make == "relative":
        monkeypatch.setenv("TIDYFOLD_DATA_DIR", "rel/dir")
    else:
        monkeypatch.setenv("TIDYFOLD_DATA_DIR", str(root))
    if make == "file":
        root.write_text("x")
    elif make == "readonly":
        root.mkdir(mode=0o500)
    elif make == "data_is_file":
        root.mkdir()
        (root / "data").write_text("x")
    elif make == "runs_is_link":
        root.mkdir()
        (root / "runs").symlink_to(env.folder)
    rc, _out, checks = run(capfd, str(env.folder))
    assert rc == 1
    assert checks["data_folder"]["ok"] is False
    assert checks["ollama"]["ok"] is True  # the other checks still run
    assert checks["model"]["ok"] is True
    assert "folder" in checks


def test_invalid_categories(env, capfd):
    put_list(env.data, '[{"name": "zqsecret"}]')
    rc, out, checks = run(capfd)
    assert rc == 1
    assert failed(checks) == ["categories"]
    assert "zqsecret" not in json.dumps(out)


def test_invalid_settings_hide_nothing(env, capfd):
    put_list(env.data)
    (env.data / "data" / "config.json").write_text('{"zqsecret": 1}')
    rc, out, checks = run(capfd)
    assert rc == 1
    assert failed(checks) == ["settings"]
    assert checks["model"]["ok"] is True
    assert "zqsecret" not in json.dumps(out)


def test_unreachable(env, capfd):
    put_list(env.data)
    env.version = ("unreachable", None)
    rc, _out, checks = run(capfd)
    assert rc == 1
    assert failed(checks) == ["ollama"]
    assert "start Ollama" in checks["ollama"]["text"]
    assert [checks[i]["ok"] for i in ("port", "ollama_version", "model")] == [None] * 3


def test_port_answered_by_something_else(env, capfd):
    put_list(env.data)
    env.version = ("not_ollama", None)
    rc, _out, checks = run(capfd)
    assert rc == 1
    assert failed(checks) == ["ollama", "port", "model"]
    assert "ollama_port" in checks["port"]["text"]


@pytest.mark.parametrize(
    "found, ok",
    [("0.40.14", False), ("0.40.15", True), ("0.40.15-rc1", True), ("0.100.0", True)],
)
def test_ollama_version(env, capfd, found, ok):
    put_list(env.data)
    env.version = ("ok", {"version": found})
    rc, _out, checks = run(capfd)
    assert checks["ollama_version"]["ok"] is ok
    assert rc == (0 if ok else 1)


def test_min_ollama_setting_is_used(env, capfd):
    put_list(env.data)
    (env.data / "data" / "config.json").write_text('{"min_ollama": "100.0.0"}')
    _rc, _out, checks = run(capfd)
    assert failed(checks) == ["ollama_version"]


@pytest.mark.parametrize(
    "models, word",
    [
        ([], "ollama pull"),
        ([{"name": "pplx-decider:latest", "size": 0, "capabilities": ["decision"]}], "locally"),
        (
            [
                {
                    "name": "pplx-decider:latest",
                    "size": 1,
                    "capabilities": ["decision"],
                    "remote_host": "x",
                }
            ],
            "remote",
        ),
        ([{"name": "pplx-decider:latest", "size": 1, "capabilities": []}], "decision"),
    ],
)
def test_model_problems(env, capfd, models, word):
    put_list(env.data)
    env.models = models
    rc, _out, checks = run(capfd)
    assert rc == 1
    assert failed(checks) == ["model"]
    assert word in checks["model"]["text"]


def test_no_ollama_program(env, capfd, monkeypatch):
    put_list(env.data)
    monkeypatch.setattr(backend, "find_program", lambda: None)
    rc, _out, checks = run(capfd)
    assert rc == 1
    assert failed(checks) == ["model"]
    # one wording for the two commands
    assert checks["model"]["text"] == plan._MODEL["no_program"]


def test_every_model_problem_is_named(env, capfd, monkeypatch):
    put_list(env.data)
    monkeypatch.setattr(backend, "verify", lambda spec, **kw: ["remote", "no_decision"])
    rc, _out, checks = run(capfd)
    assert rc == 1
    assert all(
        doctor._MODEL_PROBLEMS[p] in checks["model"]["text"] for p in ("remote", "no_decision")
    )


def test_a_check_that_was_not_made_is_no_failure(env, capfd, monkeypatch):
    put_list(env.data)
    monkeypatch.setattr(backend, "verify", lambda spec, **kw: ["unreachable"])
    rc, out, checks = run(capfd)
    assert (rc, out["ok"], checks["model"]["ok"]) == (0, True, None)


def test_folder_refused(env, capfd):
    put_list(env.data)
    (env.folder / ".git").mkdir()
    rc, _out, checks = run(capfd, str(env.folder))
    assert rc == 1
    assert failed(checks) == ["folder"]
    assert "repository or a vault" in checks["folder"]["text"]


def test_folder_protected_by_protect_extra(env, capfd):
    put_list(env.data)
    (env.data / "data" / "config.json").write_text('{"protect_extra": ["targ*"]}')
    rc, _out, checks = run(capfd, str(env.folder))
    assert rc == 1
    assert failed(checks) == ["folder"]
    assert "protect_extra" in checks["folder"]["text"]


@pytest.mark.parametrize("given", ["", "/", "{home}", "{data}", "{data}/nothing"])
def test_folder_refusals(env, capfd, tmp_path, given):
    put_list(env.data)
    given = given.format(home=tmp_path / "home", data=env.data)
    rc, _out, checks = run(capfd, given)
    assert rc == 1
    assert failed(checks) == ["folder"]


@pytest.mark.parametrize("platform, ok", [("darwin", True), ("linux", True), ("win32", False)])
def test_platform(env, capfd, monkeypatch, platform, ok):
    put_list(env.data)
    monkeypatch.setattr(doctor, "sys", SimpleNamespace(platform=platform, version_info=(3, 12, 0)))
    rc, _out, checks = run(capfd)
    assert checks["platform"]["ok"] is ok
    assert rc == (0 if ok else 1)


@pytest.mark.parametrize("version, ok", [((3, 11, 9), False), ((3, 12, 0), True)])
def test_python_version(env, capfd, monkeypatch, version, ok):
    put_list(env.data)
    monkeypatch.setattr(doctor, "sys", SimpleNamespace(platform="linux", version_info=version))
    rc, _out, checks = run(capfd)
    assert checks["python"]["ok"] is ok
    assert rc == (0 if ok else 1)


def test_a_crashing_check_hides_nothing(env, capfd, monkeypatch):
    put_list(env.data)

    def boom(*args, **kwargs):
        raise RuntimeError("zqsecret")

    monkeypatch.setattr(doctor.taxonomy, "load", boom)
    monkeypatch.setattr(doctor.backend, "version", boom)
    rc, out, checks = run(capfd, str(env.folder))
    assert rc == 1
    assert list(checks) == [*ALL, "folder"]
    assert failed(checks) == ["categories", "ollama", "port", "ollama_version"]
    assert checks["model"]["ok"] is True
    assert "zqsecret" not in json.dumps(out)


def test_registered_read_only():
    command = next(c for c in cli.iter_commands() if c.name == "doctor")
    assert command.mutating is False
    assert command.shows_names is False
