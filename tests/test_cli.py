"""Tests for derived CLI registration and runtime `mutating` enforcement."""

import fcntl
import importlib
import os
import textwrap
from pathlib import Path
from uuid import uuid4

import pytest
from guards import subpackage_dirs

from tidyfold import __version__, cli, lock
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
    folder = tmp_path / "folder"
    folder.mkdir()
    assert main(["alpha", str(folder), "--confirm"], package=pkg) == 0
    assert MUTATING.get() is False


PROBE = """
from tidyfold import cli

RECORDS = []
HOOK = [None]


def register(sub):
    p = sub.add("alpha", mutating={mutating}, help="x")

    def func(args):
        RECORDS.append((cli.MUTATING.get(), getattr(args, "confirm", None)))
        if HOOK[0]:
            HOOK[0](args)
        return 0

    p.set_defaults(func=func)
"""


@pytest.fixture
def env(tmp_path, monkeypatch):
    folder = tmp_path / "folder"
    folder.mkdir()

    def build(mutating=True):
        pkg = make_package(
            tmp_path, monkeypatch, {"alpha": PROBE.replace("{mutating}", str(mutating))}
        )
        return pkg, importlib.import_module(f"{pkg.__name__}.alpha")

    return folder, build


def lock_files():
    return [n for n in os.listdir(cli.data_dir() / "runs") if n.startswith("lock-")]


def probe_free(folder):
    st = os.stat(folder)
    fd = os.open(cli.data_dir() / lock.lock_name((st.st_dev, st.st_ino)), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def test_dry_run_no_lock_no_mutating(env):
    folder, build = env
    pkg, mod = build()
    assert main(["alpha", str(folder)], package=pkg) == 0
    assert mod.RECORDS == [(False, False)]
    assert lock_files() == []


def test_confirm_locks_and_sets_mutating(env):
    folder, build = env
    pkg, mod = build()
    seen = []

    def hook(args):
        seen.append(probe_free(folder))

    mod.HOOK[0] = hook
    assert main(["alpha", str(folder), "--confirm"], package=pkg) == 0
    assert mod.RECORDS == [(True, True)]
    assert seen == [False]
    assert MUTATING.get() is False
    assert probe_free(folder)


@pytest.mark.parametrize("exc", [FileNotFoundError("x"), RuntimeError("x"), lock.LockBusy("x")])
def test_body_exception_propagates(env, exc):
    folder, build = env
    pkg, mod = build()

    def hook(args):
        raise exc

    mod.HOOK[0] = hook
    with pytest.raises(type(exc)):
        main(["alpha", str(folder), "--confirm"], package=pkg)
    assert MUTATING.get() is False
    assert probe_free(folder)


def test_busy_returns_3(env, capsys):
    folder, build = env
    pkg, mod = build()
    with lock.acquire(cli.data_dir(), folder):
        assert main(["alpha", str(folder), "--confirm"], package=pkg) == 3
    assert mod.RECORDS == []
    assert os.path.realpath(folder) in capsys.readouterr().err


def test_dry_run_while_locked_runs(env):
    folder, build = env
    pkg, mod = build()
    with lock.acquire(cli.data_dir(), folder):
        assert main(["alpha", str(folder)], package=pkg) == 0
    assert mod.RECORDS == [(False, False)]


def test_require_mutating_dry_run_raises(env):
    folder, build = env
    pkg, mod = build()
    mod.HOOK[0] = lambda args: cli.require_mutating()
    with pytest.raises(NotMutating):
        main(["alpha", str(folder)], package=pkg)
    assert main(["alpha", str(folder), "--confirm"], package=pkg) == 0


def test_non_mutating_rejects_confirm(env):
    _folder, build = env
    pkg, _mod = build(mutating=False)
    with pytest.raises(SystemExit) as e:
        main(["alpha", "--confirm"], package=pkg)
    assert e.value.code == 2
    assert main(["alpha"], package=pkg) == 0


def test_mutating_requires_target(env):
    _folder, build = env
    pkg, _mod = build()
    with pytest.raises(SystemExit) as e:
        main(["alpha"], package=pkg)
    assert e.value.code == 2


@pytest.mark.parametrize("flags", [[], ["--confirm"]])
def test_missing_target_returns_2(env, tmp_path, flags, capsys):
    _folder, build = env
    pkg, mod = build()
    assert main(["alpha", str(tmp_path / "missing"), *flags], package=pkg) == 2
    assert mod.RECORDS == []
    assert lock_files() == []
    assert capsys.readouterr().err.startswith("tidyfold: ")


def test_bad_data_dir_returns_2(env, monkeypatch, capsys):
    folder, build = env
    pkg, mod = build()
    monkeypatch.setenv("TIDYFOLD_DATA_DIR", "relative/dir")
    assert main(["alpha", str(folder), "--confirm"], package=pkg) == 2
    assert "data" in capsys.readouterr().err.lower()
    assert mod.RECORDS == []


def test_own_lock_symlink_returns_2(env, tmp_path, capsys):
    folder, build = env
    pkg, mod = build()
    st = os.stat(folder)
    name = lock.lock_name((st.st_dev, st.st_ino))
    target = tmp_path / "tgt"
    target.write_text("t")
    (cli.data_dir() / name).symlink_to(target)
    assert main(["alpha", str(folder), "--confirm"], package=pkg) == 2
    assert name.name in capsys.readouterr().err
    assert mod.RECORDS == []
    assert target.read_text() == "t"


@pytest.mark.parametrize("flags", [[], ["--confirm"]])
def test_body_gets_resolved_target(env, tmp_path, flags):
    folder, build = env
    pkg, mod = build()
    (tmp_path / "ln").symlink_to(folder)
    seen = []
    mod.HOOK[0] = lambda args: seen.append((args.target, args.lock))
    assert main(["alpha", str(tmp_path / "ln"), *flags], package=pkg) == 0
    ((target, lk),) = seen
    assert target == Path(os.path.realpath(folder))
    if flags:
        st = os.stat(folder)
        assert lk.key == (st.st_dev, st.st_ino)
    else:
        assert lk is None


def test_body_target_is_folder_the_lock_resolved(env, tmp_path, monkeypatch):
    folder, build = env
    pkg, mod = build()
    other = tmp_path / "other"
    other.mkdir()
    real_acquire = lock.acquire
    monkeypatch.setattr(cli.lock, "acquire", lambda root, _target: real_acquire(root, other))
    seen = []
    mod.HOOK[0] = lambda args: seen.append((args.target, args.lock.target))
    assert main(["alpha", str(folder), "--confirm"], package=pkg) == 0
    expected = os.path.realpath(other)
    assert seen == [(Path(expected), expected)]
