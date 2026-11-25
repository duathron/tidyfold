"""Tests for derived CLI registration and runtime `mutating` enforcement."""

import importlib
import textwrap
from pathlib import Path
from uuid import uuid4

import pytest
from guards import subpackage_dirs

from tidyfold import __version__
from tidyfold.cli import MUTATING, Command, NotMutating, iter_commands, main, require_mutating

SRC = Path(__file__).resolve().parents[1] / "src"


def make_package(tmp_path, monkeypatch, modules: dict[str, str]):
    name = f"fakepkg_{uuid4().hex}"
    pkg = tmp_path / name
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    for mod, body in modules.items():
        (pkg / f"{mod}.py").write_text(textwrap.dedent(body))
    monkeypatch.syspath_prepend(str(tmp_path))
    importlib.invalidate_caches()
    return importlib.import_module(name)


def reg(mutating: bool, body: str = "return 0") -> str:
    return f"""
    from tidyfold.cli import require_mutating

    def register(sub):
        p = sub.add("alpha", mutating={mutating}, help="x")
        def func(args):
            {body}
        p.set_defaults(func=func)
    """


def test_discovers_planted_module(tmp_path, monkeypatch):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": reg(True)})
    assert iter_commands(pkg) == [Command("alpha", f"{pkg.__name__}.alpha", True)]


def test_ignores_module_without_register(tmp_path, monkeypatch):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": reg(True), "beta": "X = 1\n"})
    assert [c.name for c in iter_commands(pkg)] == ["alpha"]


def test_mutating_flag_recorded(tmp_path, monkeypatch):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": reg(False)})
    assert iter_commands(pkg)[0].mutating is False


def test_no_subpackages():
    assert subpackage_dirs(SRC / "tidyfold") == []


def test_subpackage_dirs_lists_plain_dir(tmp_path):
    root = tmp_path / "root"
    (root / "x").mkdir(parents=True)
    assert subpackage_dirs(root) == [root / "x"]


def test_subpackage_dirs_ignores_pycache(tmp_path):
    root = tmp_path / "root"
    (root / "__pycache__").mkdir(parents=True)
    assert subpackage_dirs(root) == []


def test_version_exits_zero(capsys):
    with pytest.raises(SystemExit) as e:
        main(["--version"])
    assert e.value.code == 0
    assert capsys.readouterr().out.strip() == f"tidyfold {__version__}"


def test_unknown_command_exit_2():
    with pytest.raises(SystemExit) as e:
        main(["nonexistent-command"])
    assert e.value.code == 2


def test_require_mutating_outside_command():
    with pytest.raises(NotMutating):
        require_mutating()


def test_require_mutating_in_non_mutating_command(tmp_path, monkeypatch):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": reg(False, "require_mutating(); return 0")})
    with pytest.raises(NotMutating):
        main(["alpha"], package=pkg)
    assert MUTATING.get() is False


def test_require_mutating_in_mutating_command(tmp_path, monkeypatch):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": reg(True, "require_mutating(); return 0")})
    assert main(["alpha"], package=pkg) == 0
    assert MUTATING.get() is False
