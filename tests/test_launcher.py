"""`bin/tidyfold`: finds a Python, runs only the code next to itself (M3).

Most tests copy the launcher next to a stand-in package that reports what it was given; the last
one starts the real launcher.
"""

import json
import os
import shutil
import stat
import sys
import tomllib
from pathlib import Path

import pytest
from subproc import run_group

REPO = Path(__file__).resolve().parents[1]
LAUNCHER = REPO / "bin" / "tidyfold"
BASE_PYTHON = os.path.realpath(sys.executable)  # outside the venv: tidyfold is not installed there

STUB = """
import json, os, sys
try:
    import json.tool
except ImportError:
    pass
print(json.dumps({
    "who": "own",
    "file": __file__,
    "argv": sys.argv[1:],
    "path": os.environ.get("PYTHONPATH"),
    "python": sorted(k for k in os.environ if k.startswith("PYTHON")),
    "flags": [sys.flags.safe_path, sys.dont_write_bytecode],
    "search": os.environ["PATH"],
    "stdin": sys.stdin.read(),
}))
sys.exit(int(os.environ.get("STUB_RC", "0")))
"""


def install(where: Path, *, launcher_text: str | None = None) -> Path:
    """A plugin folder below `where`: the launcher and a stand-in package."""
    package = where / "src" / "tidyfold"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "__main__.py").write_text(STUB)
    (where / "bin").mkdir()
    launcher = where / "bin" / "tidyfold"
    launcher.write_text(launcher_text or LAUNCHER.read_text(encoding="utf-8"), encoding="utf-8")
    launcher.chmod(0o755)
    return launcher


def tools(where: Path, name: str = "python3.12", target: str = BASE_PYTHON) -> str:
    """A PATH folder with one interpreter."""
    where.mkdir(exist_ok=True)
    (where / name).symlink_to(target)
    return str(where)


def script(path: Path, body: str) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def plugin(tmp_path):
    return install(tmp_path / "plugin")


@pytest.fixture
def path(tmp_path):
    return tools(tmp_path / "tools")


def start(launcher, *args, path, cwd, **env):
    env = {"PATH": path, "HOME": os.environ["HOME"], **env}
    rc, out, err = run_group([str(launcher), *args], env=env, cwd=cwd)
    return rc, out, err


def report(launcher, *args, path, cwd, **env) -> dict:
    rc, out, err = start(launcher, *args, path=path, cwd=cwd, **env)
    assert (rc, err) == (0, ""), (rc, out, err)
    return json.loads(out)


def test_executable():
    assert os.access(LAUNCHER, os.X_OK)


def test_runs_own_package(plugin, path, tmp_path):
    got = report(plugin, path=path, cwd=tmp_path)
    src = plugin.parent.parent.resolve() / "src"
    assert Path(got["file"]) == src / "tidyfold" / "__main__.py"
    assert got["path"] == str(src)
    assert got["flags"] == [True, True]
    assert got["search"] == path  # the caller's PATH reaches tidyfold (it looks for ollama)
    assert not list(plugin.parent.parent.rglob("__pycache__"))


def planted(where: Path) -> None:
    """A downloaded folder that carries its own `tidyfold` and `json`."""
    (where / "tidyfold").mkdir(parents=True)
    (where / "tidyfold" / "__init__.py").write_text("")
    (where / "tidyfold" / "__main__.py").write_text("print('planted')")
    (where / "json").mkdir()
    (where / "json" / "__init__.py").write_text("print('planted json'); raise SystemExit(9)")
    (where / "json.py").write_text("print('planted json'); raise SystemExit(9)")


def test_planted_in_current_folder(plugin, path, tmp_path):
    downloads = tmp_path / "Downloads"
    planted(downloads)
    got = report(plugin, path=path, cwd=downloads)
    assert got["who"] == "own"


def test_planted_in_foreign_pythonpath(plugin, path, tmp_path):
    foreign = tmp_path / "foreign"
    planted(foreign)
    got = report(plugin, path=path, cwd=tmp_path, PYTHONPATH=str(foreign))
    assert got["who"] == "own"
    assert str(foreign) not in got["path"]


def test_other_python_variables_are_unset(plugin, path, tmp_path):
    foreign = tmp_path / "foreign"
    planted(foreign)
    got = report(
        plugin,
        path=path,
        cwd=tmp_path,
        PYTHONHOME=str(foreign),
        PYTHONSTARTUP=str(foreign / "json.py"),
        PYTHONPYCACHEPREFIX=str(foreign),
        PYTHONWARNINGS="error",
        PYTHONUSERBASE=str(foreign),
        PYTHONINSPECT="1",
        PYTHON_X="two\nlines\nPYTHONFAKE=1",
    )
    assert got["python"] == ["PYTHONPATH"]


def test_path_with_relative_entries_runs_nothing_from_current_folder(plugin, path, tmp_path):
    downloads = tmp_path / "Downloads"
    for name in ("python3.14", "python3", "env", "sed", "readlink", "dirname"):
        script(downloads / name, "echo planted")
    got = report(plugin, path=f".::{path}", cwd=downloads, PYTHONPATH="x")
    assert got["who"] == "own"


def test_symlinks(plugin, path, tmp_path):
    """Absolute link, relative link to that link, both outside the plugin folder."""
    links = tmp_path / "some where"
    links.mkdir()
    (links / "first").symlink_to(plugin)
    (links / "-second").symlink_to("first")
    planted(links)
    for name in ("first", "-second"):
        got = report(links / name, path=path, cwd=links)
        assert Path(got["file"]).is_relative_to(plugin.parent.parent.resolve())


def test_called_through_sh_with_a_bare_name(plugin, path, tmp_path):
    env = {"PATH": path, "HOME": os.environ["HOME"]}
    rc, out, _err = run_group(["/bin/sh", "tidyfold"], env=env, cwd=plugin.parent)
    assert rc == 0
    assert json.loads(out)["who"] == "own"


@pytest.mark.parametrize("folder", ["mit Leerzeichen und Ümlaut", "a$(touch x)b'\"*"])
def test_odd_folder_name(path, tmp_path, folder):
    launcher = install(tmp_path / folder)
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    got = report(launcher, path=path, cwd=cwd)
    assert Path(got["file"]).is_relative_to((tmp_path / folder).resolve())
    assert list(cwd.iterdir()) == []


def test_arguments_arrive_unchanged(plugin, path, tmp_path):
    args = ["a b", "new\nline", "-x", "--", "", "*", "$HOME", "ü", "-c"]
    got = report(plugin, *args, path=path, cwd=tmp_path)
    assert got["argv"] == args


@pytest.mark.parametrize("code", [0, 1, 2, 3, 130])
def test_exit_code(plugin, path, tmp_path, code):
    rc, _out, _err = start(plugin, path=path, cwd=tmp_path, STUB_RC=str(code))
    assert rc == code


def confined(tmp_path: Path) -> Path:
    """The launcher with its fixed Homebrew folders pointed into `tmp_path`."""
    text = LAUNCHER.read_text(encoding="utf-8")
    for fixed in ("/opt/homebrew/bin", "/usr/local/bin", "/home/linuxbrew/.linuxbrew/bin"):
        assert fixed in text
        text = text.replace(fixed, f"{tmp_path}/fixed{fixed}")
    return install(tmp_path / "confined", launcher_text=text)


def test_no_suitable_python(tmp_path):
    launcher = confined(tmp_path)
    old = tmp_path / "old"
    for name in ("python3.14", "python3.13", "python3.12", "python3"):
        script(old / name, "exit 1")  # what the version probe of an old Python answers
    for search in (str(old), "", str(tmp_path / "none")):
        rc, out, err = start(launcher, path=search, cwd=tmp_path)
        assert (rc, out) == (2, ""), err
        assert err == "tidyfold: Python 3.12 or newer is required; install it and try again\n"


def test_too_old_python_is_passed_over(plugin, tmp_path):
    """The fake runs the launcher's own probe code, with the version of an old Python."""
    old = tmp_path / "old"
    fake = "import sys; sys.version_info = (3, 11, 9); exec(sys.argv[1])"
    script(old / "python3.14", f'exec "{BASE_PYTHON}" -I -B -c "{fake}" "$4"')
    path = tools(tmp_path / "tools", "python3")
    got = report(plugin, path=f"{old}:{path}", cwd=tmp_path)
    assert got["who"] == "own"


def test_homebrew_folder_is_searched(tmp_path):
    launcher = confined(tmp_path)
    brew = tmp_path / "fixed" / "opt" / "homebrew" / "bin"
    brew.parent.mkdir(parents=True)
    tools(tmp_path / "fixed" / "opt" / "homebrew" / "bin", "python3.13")
    assert report(launcher, path="", cwd=tmp_path)["who"] == "own"


def test_colon_in_the_folder_name_is_refused(path, tmp_path):
    """PYTHONPATH would split it, and the second half is relative to the current folder."""
    launcher = install(tmp_path / "a:b")
    cwd = tmp_path / "cwd"
    planted(cwd / "b" / "src")
    rc, out, err = start(launcher, path=path, cwd=cwd)
    assert (rc, out) == (2, "")
    assert err.startswith("tidyfold: ")


def test_missing_code_is_refused(path, tmp_path):
    launcher = install(tmp_path / "broken")
    (tmp_path / "broken" / "src" / "tidyfold" / "__main__.py").rename(tmp_path / "gone")
    rc, out, err = start(launcher, path=path, cwd=tmp_path)
    assert (rc, out) == (2, "")
    assert err == "tidyfold: the program files are not next to the launcher\n"


def test_symlink_loop_ends(path, tmp_path):
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    env = {"PATH": path, "HOME": os.environ["HOME"]}
    rc, out, _err = run_group(["/bin/sh", str(loop)], env=env, cwd=tmp_path, timeout=20)
    assert rc != 0 and out == ""


def test_real_launcher_from_a_plain_copy(tmp_path, path):
    """No .venv, no package metadata of its own; a foreign tidyfold 9.9.9 lies on the path."""
    tree = tmp_path / "clone"
    for part in ("bin", "src"):
        shutil.copytree(REPO / part, tree / part, ignore=shutil.ignore_patterns("__pycache__"))
    cwd = tmp_path / "elsewhere"
    cwd.mkdir()
    before = start(tree / "bin" / "tidyfold", "--version", path=path, cwd=cwd)
    foreign = tree / "src" / "tidyfold-9.9.9.dist-info"
    foreign.mkdir()
    (foreign / "METADATA").write_text("Metadata-Version: 2.1\nName: tidyfold\nVersion: 9.9.9\n")
    after = start(tree / "bin" / "tidyfold", "--version", path=path, cwd=cwd)
    with (REPO / "pyproject.toml").open("rb") as fh:
        version = tomllib.load(fh)["project"]["version"]
    assert before == after == (0, f"tidyfold {version}\n", "")


def test_shell_syntax():
    rc, _out, err = run_group(["/bin/sh", "-n", str(LAUNCHER)], env={"PATH": "/usr/bin:/bin"})
    assert (rc, err) == (0, "")


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed")
def test_shellcheck():
    env = {"PATH": os.environ["PATH"]}
    rc, out, _err = run_group([shutil.which("shellcheck"), "-s", "sh", str(LAUNCHER)], env=env)
    assert rc == 0, out
