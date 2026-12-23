"""Tests for derived CLI registration and runtime `mutating` enforcement."""

import argparse
import ast
import errno
import fcntl
import importlib
import logging
import os
import sys
import textwrap
import threading
import warnings
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from guards import subpackage_dirs
from subproc import child_env, run_group, run_python

from tidyfold import __version__, cli, config, lock, paths, view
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

    MARK = []

    def register(sub):
        p = sub.add(
            "alpha", mutating={mutating}, help="x", sample=lambda d: [["alpha"]], shows_names=False
        )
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


def test_require_mutating_in_non_mutating_command(tmp_path, monkeypatch, capsys):
    body = "require_mutating(); MARK.append(1); return 0"
    pkg = make_package(tmp_path, monkeypatch, {"alpha": reg(False, body)})
    assert main(["alpha"], package=pkg) == 1
    assert capsys.readouterr().err == "tidyfold: internal error (NotMutating)\n"
    assert importlib.import_module(f"{pkg.__name__}.alpha").MARK == []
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
    p = sub.add(
        "alpha", mutating={mutating}, help="x", sample=lambda d: [["alpha"]], shows_names=False
    )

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
    d = lock.user_root() / "runs" / "locks" / "private"
    return os.listdir(d) if d.exists() else []


def probe_free(folder):
    st = os.stat(folder)
    fd = os.open(lock.user_root() / lock.lock_name((st.st_dev, st.st_ino)), os.O_RDWR)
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
    assert len(lock_files()) == 1


@pytest.mark.parametrize("exc", [FileNotFoundError("x"), RuntimeError("x")])
def test_body_exception_reported(env, exc, capsys):
    folder, build = env
    pkg, mod = build()

    def hook(args):
        raise exc

    mod.HOOK[0] = hook
    assert main(["alpha", str(folder), "--confirm"], package=pkg) == 1
    assert capsys.readouterr().err == f"tidyfold: internal error ({type(exc).__name__})\n"
    assert MUTATING.get() is False
    assert probe_free(folder)


def test_busy_returns_3(env, capsys, file_layer_only):
    folder, build = env
    pkg, mod = build()
    with lock.acquire(lock.user_root(), folder):
        assert main(["alpha", str(folder), "--confirm"], package=pkg) == 3
    assert mod.RECORDS == []
    assert os.path.realpath(folder) in capsys.readouterr().err


def test_dry_run_while_locked_runs(env, file_layer_only):
    folder, build = env
    pkg, mod = build()
    with lock.acquire(lock.user_root(), folder):
        assert main(["alpha", str(folder)], package=pkg) == 0
    assert mod.RECORDS == [(False, False)]


def test_other_data_root_moved_target_is_refused(env, tmp_path, monkeypatch, file_layer_only):
    """C5: the lock files live per user, so a run with another data root still sees the holder."""
    _folder, build = env
    pkg, mod = build()
    x = tmp_path / "p" / "x"
    x.mkdir(parents=True)
    q = tmp_path / "q"
    q.mkdir()
    other = tmp_path / "data2"
    other.mkdir()
    holder = lock.acquire(lock.user_root(), x)
    try:
        os.rename(x, q / "x2")
        monkeypatch.setenv("TIDYFOLD_DATA_DIR", str(other))
        assert main(["alpha", str(q), "--confirm"], package=pkg) == 3
        assert mod.RECORDS == []
    finally:
        holder.release()


def test_require_mutating_dry_run_raises(env, capsys):
    folder, build = env
    pkg, mod = build()
    mod.HOOK[0] = lambda args: cli.require_mutating()
    assert main(["alpha", str(folder)], package=pkg) == 1
    assert capsys.readouterr().err == "tidyfold: internal error (NotMutating)\n"
    assert MUTATING.get() is False
    mod.HOOK[0] = None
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
    lock.lock_dir(lock.user_root())
    (lock.user_root() / name).symlink_to(target)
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


# ------------------------------------------------------------------ view, output, hooks

KANARIE = "zq" + "kanarie"


def hook_raising(env, exc_factory):
    folder, build = env
    pkg, mod = build()

    def hook(args):
        raise exc_factory()

    mod.HOOK[0] = hook
    return folder, pkg


def test_sample_required(tmp_path, monkeypatch):
    src = """
    def register(sub):
        sub.add("alpha", mutating=False, help="x", shows_names=False)
    """
    pkg = make_package(tmp_path, monkeypatch, {"alpha": src})
    with pytest.raises(TypeError):
        cli.build_parser(pkg)


def test_view_on_args(env):
    folder, build = env
    pkg, mod = build()
    seen = []
    mod.HOOK[0] = lambda args: seen.append(args.view.private)
    assert main(["alpha", str(folder)], package=pkg) == 0
    assert main(["--private-names", "alpha", str(folder)], package=pkg) == 0
    assert seen == [False, True]


@pytest.mark.parametrize("flags", [[], ["--private-names"]])
def test_exception_hides_message(env, capsys, flags):
    name = "/t/" + KANARIE + "vogel.pdf"
    folder, pkg = hook_raising(env, lambda: FileNotFoundError(2, "x", name))
    assert main([*flags, "alpha", str(folder)], package=pkg) == 1
    cap = capsys.readouterr()
    assert cap.out == ""
    assert cap.err == "tidyfold: internal error (FileNotFoundError)\n"


def test_handler_failure_is_contained(tmp_path, monkeypatch):
    body = 'raise ValueError("zq" + "kanarie")'
    pkg = make_package(tmp_path, monkeypatch, {"alpha": reg(False, body)})
    code = (
        "import sys, importlib\n"
        "from tidyfold import cli\n"
        "pkg = importlib.import_module(sys.argv[1])\n"
        "orig = cli._stderr\n"
        "state = []\n"
        "def bad(text):\n"
        "    if not state:\n"
        "        state.append(1)\n"
        "        raise OSError('boom')\n"
        "    orig(text)\n"
        "cli._stderr = bad\n"
        "sys.exit(cli.main(['alpha'], pkg))\n"
    )
    rc, _out, err = run_python(code, pkg.__name__, env=child_env(tmp_path))
    assert rc == 1
    assert err == "tidyfold: internal error\n"
    assert "kanarie" not in err
    assert "Traceback" not in err


def test_system_exit_str_hidden(env, capsys):
    folder, pkg = hook_raising(env, lambda: SystemExit(KANARIE))
    assert main(["alpha", str(folder)], package=pkg) == 1
    err = capsys.readouterr().err
    assert err == "tidyfold: internal error (SystemExit)\n"
    assert "kanarie" not in err


def test_system_exit_int_passes(env):
    folder, pkg = hook_raising(env, lambda: SystemExit(4))
    with pytest.raises(SystemExit) as e:
        main(["alpha", str(folder)], package=pkg)
    assert e.value.code == 4


def test_keyboard_interrupt(env, capsys):
    folder, pkg = hook_raising(env, KeyboardInterrupt)
    assert main(["alpha", str(folder)], package=pkg) == 130
    assert capsys.readouterr().err == "tidyfold: interrupted\n"


@pytest.fixture
def save_spy(monkeypatch):
    calls = []

    def spy(self):
        calls.append(1)

    monkeypatch.setattr(view.View, "save", spy)
    return calls


def test_save_called_once(env, save_spy):
    folder, build = env
    pkg, mod = build()
    assert main(["alpha", str(folder)], package=pkg) == 0
    assert len(save_spy) == 1
    mod.HOOK[0] = lambda args: 1 / 0
    assert main(["alpha", str(folder)], package=pkg) == 1
    assert len(save_spy) == 2

    def exit4(args):
        raise SystemExit(4)

    mod.HOOK[0] = exit4
    with pytest.raises(SystemExit):
        main(["alpha", str(folder)], package=pkg)
    assert len(save_spy) == 3


def test_save_failure_rc1(env, monkeypatch, capsys):
    folder, build = env
    pkg, mod = build()

    def bad(self):
        raise OSError("boom " + KANARIE)

    monkeypatch.setattr(view.View, "save", bad)
    assert main(["alpha", str(folder)], package=pkg) == 1
    assert capsys.readouterr().err == "tidyfold: could not save placeholders (OSError)\n"

    def exit4(args):
        raise SystemExit(4)

    mod.HOOK[0] = exit4
    with pytest.raises(SystemExit) as e:
        main(["alpha", str(folder)], package=pkg)
    assert e.value.code == 4


def test_busy_private_hides_path(env, capsys):
    folder, build = env
    pkg, mod = build()
    sub = folder / (KANARIE + "-dir")
    sub.mkdir()
    with lock.acquire(lock.user_root(), sub):
        assert main(["--private-names", "alpha", str(folder), "--confirm"], package=pkg) == 3
    assert capsys.readouterr().err == "tidyfold: folder is in use by another run\n"
    assert mod.RECORDS == []


def test_fail_escapes_control_chars(env, tmp_path, capsys):
    _folder, build = env
    pkg, _mod = build()
    missing = tmp_path / ("m" + chr(7) + "x")
    assert main(["alpha", str(missing)], package=pkg) == 2
    err = capsys.readouterr().err
    assert "\\u{0007}" in err
    assert chr(7) not in err


def test_user_error(env, capsys):
    folder, pkg = hook_raising(env, lambda: view.UserError("bad setting" + chr(7)))
    assert main(["alpha", str(folder)], package=pkg) == 2
    assert capsys.readouterr().err == "tidyfold: bad setting\\u{0007}\n"


UNRAISABLE = """
def register(sub):
    p = sub.add("alpha", mutating=False, help="x", sample=lambda d: [["alpha"]], shows_names=False)

    def func(args):
        class Boom:
            def __del__(self):
                raise ValueError("zq" + "kanarie")

        b = Boom()
        del b
        return 0

    p.set_defaults(func=func)
"""

THREAD = """
import threading


def register(sub):
    p = sub.add("alpha", mutating=False, help="x", sample=lambda d: [["alpha"]], shows_names=False)

    def boom():
        raise ValueError("zq" + "kanarie")

    def func(args):
        t = threading.Thread(target=boom)
        t.start()
        t.join()
        return 0

    p.set_defaults(func=func)
"""

SHUTDOWN = """
class Boom:
    def __del__(self):
        raise ValueError("zq" + "kanarie")


KEEP = Boom()


def register(sub):
    p = sub.add("alpha", mutating=False, help="x", sample=lambda d: [["alpha"]], shows_names=False)
    p.set_defaults(func=lambda args: 0)
"""

CALL_RUN = (
    "import sys, importlib\n"
    "from tidyfold import cli\n"
    "pkg = importlib.import_module(sys.argv[1])\n"
    "cli.run(['alpha'], pkg)\n"
)


@pytest.mark.parametrize("src", [UNRAISABLE, THREAD], ids=["unraisable", "thread"])
def test_hooks_hide_message(tmp_path, monkeypatch, src):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": src})
    rc, _out, err = run_python(CALL_RUN, pkg.__name__, env=child_env(tmp_path))
    assert rc == 0
    assert "tidyfold: internal error (ValueError)" in err
    assert "kanarie" not in err
    assert "Traceback" not in err


def test_run_installs_hooks(tmp_path, monkeypatch):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": SHUTDOWN})
    rc, _out, err = run_python(CALL_RUN, pkg.__name__, env=child_env(tmp_path))
    assert rc == 0
    assert "tidyfold: internal error (ValueError)" in err
    assert "kanarie" not in err
    assert "Traceback" not in err


# ------------------------------------------------------------------ process-lifetime sinks

CALL_RUN_ARGV = (
    "import sys, importlib\n"
    "from tidyfold import cli\n"
    "pkg = importlib.import_module(sys.argv[1])\n"
    "cli.run(sys.argv[2:], pkg)\n"
)

MODES = [[], ["--private-names"]]
MODE_IDS = ["plain", "private"]


def one_command(body: str, head: str = "") -> str:
    return f"""
{head}

def register(sub):
    p = sub.add("alpha", mutating=False, help="x", sample=lambda d: [["alpha"]], shows_names=False)

    def func(args):
{textwrap.indent(textwrap.dedent(body), " " * 8)}

    p.set_defaults(func=func)
"""


def run_alpha(tmp_path, monkeypatch, src, flags):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": src})
    return run_python(CALL_RUN_ARGV, pkg.__name__, *flags, "alpha", env=child_env(tmp_path))


LOGGING_CMD = one_command(
    'logging.getLogger("x").error("zq" + "kanarie")\nreturn 0', head="import logging"
)
ATEXIT_WARN_CMD = one_command(
    'atexit.register(lambda: warnings.warn("zq" + "kanarie"))\nreturn 0',
    head="import atexit, warnings",
)
THREAD_WARN_CMD = one_command(
    "def late():\n"
    "    time.sleep(0.5)\n"
    '    warnings.warn("zq" + "kanarie")\n'
    "threading.Thread(target=late).start()\n"
    "return 0",
    head="import threading, time, warnings",
)


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_run_hides_log_message(tmp_path, monkeypatch, flags):
    rc, out, err = run_alpha(tmp_path, monkeypatch, LOGGING_CMD, flags)
    assert rc == 0
    assert err == ""
    assert out == ""


BROKEN_HANDLER_CMD = one_command(
    "class Broken:\n"
    "    def write(self, text):\n"
    "        raise OSError('zq' + 'kanarie')\n"
    "    def flush(self):\n"
    "        pass\n"
    "log = logging.getLogger('y')\n"
    "log.propagate = False\n"
    "log.addHandler(logging.StreamHandler(Broken()))\n"
    "log.error('zq' + 'kanarie')\n"
    "return 0",
    head="import logging",
)


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_run_hides_logging_handler_errors(tmp_path, monkeypatch, flags):
    rc, out, err = run_alpha(tmp_path, monkeypatch, BROKEN_HANDLER_CMD, flags)
    assert (rc, out, err) == (0, "", "")


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_run_hides_atexit_warning(tmp_path, monkeypatch, flags):
    rc, _out, err = run_alpha(tmp_path, monkeypatch, ATEXIT_WARN_CMD, flags)
    assert rc == 0
    assert err == ""


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_run_hides_late_thread_warning(tmp_path, monkeypatch, flags):
    rc, _out, err = run_alpha(tmp_path, monkeypatch, THREAD_WARN_CMD, flags)
    assert rc == 0
    assert err == ""


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
@pytest.mark.parametrize("ending", ["return 0", "raise SystemExit(3)"], ids=["return", "exit"])
def test_run_hides_shutdown_resource_warning(tmp_path, monkeypatch, flags, ending):
    leaked = tmp_path / ("zq" + "kanarie" + ".txt")
    cmd = one_command(f'globals()["KEEP"] = open({str(leaked)!r}, "w")\n{ending}')
    pkg = make_package(tmp_path, monkeypatch, {"alpha": cmd})
    env = child_env(tmp_path)
    argv = [sys.executable, "-X", "dev", "-c", CALL_RUN_ARGV, pkg.__name__, *flags, "alpha"]
    rc, out, err = run_group(argv, env=env)
    assert rc == (0 if ending == "return 0" else 3)
    assert leaked.exists()
    assert "zq" + "kanarie" not in err + out


def test_main_restores_process_sinks(env, monkeypatch):
    folder, build = env
    pkg, _mod = build()
    marks = {
        (warnings, "showwarning"): lambda *a, **k: None,
        (logging, "lastResort"): logging.NullHandler(),
        (logging, "raiseExceptions"): True,
        (sys, "unraisablehook"): lambda u: None,
        (threading, "excepthook"): lambda a: None,
    }
    for (mod, attr), value in marks.items():
        monkeypatch.setattr(mod, attr, value)
    assert main(["alpha", str(folder)], package=pkg) == 0
    for (mod, attr), value in marks.items():
        assert getattr(mod, attr) is value, attr


BAD_EXIT = {
    "str": 'return "zq" + "kanarie"',
    "list": 'return ["zq" + "kanarie"]',
    "none": "return None",
}


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
@pytest.mark.parametrize("case", sorted(BAD_EXIT))
def test_bad_exit_value(tmp_path, monkeypatch, case, flags):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": one_command(BAD_EXIT[case])})
    rc, out, err = run_python(CALL_RUN_ARGV, pkg.__name__, *flags, "alpha", env=child_env(tmp_path))
    assert rc == 1
    assert err == "tidyfold: internal error (bad exit value)\n"
    assert out == ""


def test_private_bad_target_fixed_text(env, tmp_path, capsys):
    _folder, build = env
    pkg, mod = build()
    gone = tmp_path / ("zq" + "kanarie" + "-gone")
    link = tmp_path / "ln"
    link.symlink_to(gone)
    assert main(["--private-names", "alpha", str(link), "--confirm"], package=pkg) == 2
    assert capsys.readouterr().err == "tidyfold: target folder unusable\n"
    assert mod.RECORDS == []


def test_plain_bad_target_keeps_escaped_message(env, tmp_path, capsys):
    _folder, build = env
    pkg, _mod = build()
    missing = tmp_path / "missing-dir"
    assert main(["alpha", str(missing), "--confirm"], package=pkg) == 2
    err = capsys.readouterr().err
    assert err.startswith("tidyfold: cannot use target folder ")
    assert "missing-dir" in err


def test_private_lock_error_fixed_text(env, capsys):
    folder, build = env
    pkg, mod = build()
    st = os.stat(folder)
    name = lock.lock_name((st.st_dev, st.st_ino))
    lock.lock_dir(lock.user_root())
    (lock.user_root() / name).symlink_to(folder)
    assert main(["--private-names", "alpha", str(folder), "--confirm"], package=pkg) == 2
    assert capsys.readouterr().err == "tidyfold: lock error\n"
    assert mod.RECORDS == []


@pytest.mark.parametrize("flags", [[], ["--private-names"]])
def test_cli_unlockable_folder(env, monkeypatch, capsys, flags):
    folder, build = env
    pkg, mod = build()
    real, key = lock.resolve(folder)
    real_flock = fcntl.flock

    def fake(fd, op):
        st = os.fstat(fd)
        if (st.st_dev, st.st_ino) == key:
            raise OSError(errno.ENOTSUP, "no flock here")
        return real_flock(fd, op)

    monkeypatch.setattr(lock.fcntl, "flock", fake)
    assert main([*flags, "alpha", str(folder), "--confirm"], package=pkg) == 2
    err = capsys.readouterr().err
    if flags:
        assert err == "tidyfold: lock error\n"
    else:
        assert err.startswith(f"tidyfold: cannot lock folder {real}:")
    assert mod.RECORDS == []


def test_command_dest_is_public(env, tmp_path):
    folder, build = env
    pkg, _mod = build()
    args = cli.build_parser(pkg).parse_args(["alpha", str(folder)])
    assert args.tidyfold_command.name == "alpha"
    assert not hasattr(args, "_command")


# ------------------------------------------------------------------ exits and entry point


def test_module_entry_prints_version():
    rc, out, err = run_group([sys.executable, "-m", "tidyfold", "--version"], env=child_env(SRC))
    assert (rc, err) == (0, "")
    assert out == f"tidyfold {__version__}\n"


def test_main_module_calls_cli_run():
    tree = ast.parse((SRC / "tidyfold" / "__main__.py").read_text(encoding="utf-8"))
    guard = [
        n
        for n in tree.body
        if isinstance(n, ast.If)
        and isinstance(n.test, ast.Compare)
        and isinstance(n.test.left, ast.Name)
        and n.test.left.id == "__name__"
    ]
    assert len(guard) == 1
    calls = [n for n in ast.walk(guard[0]) if isinstance(n, ast.Call)]
    assert [ast.unparse(c.func) for c in calls] == ["cli.run"]


def test_system_exit_none_reraised(env):
    folder, pkg = hook_raising(env, lambda: SystemExit(None))
    with pytest.raises(SystemExit) as e:
        main(["alpha", str(folder)], package=pkg)
    assert e.value.code is None


def test_system_exit_none_is_rc_0(tmp_path, monkeypatch):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": one_command("raise SystemExit()")})
    rc, out, err = run_python(CALL_RUN_ARGV, pkg.__name__, "alpha", env=child_env(tmp_path))
    assert (rc, out, err) == (0, "", "")


def test_save_collision_fixed_line(env, monkeypatch, capsys):
    folder, build = env
    pkg, _mod = build()

    def bad(self):
        raise view.PlaceholderCollision(KANARIE)

    monkeypatch.setattr(view.View, "save", bad)
    assert main(["alpha", str(folder)], package=pkg) == 1
    err = capsys.readouterr().err
    assert err == "tidyfold: could not save placeholders (PlaceholderCollision)\n"


class BrokenStderr:
    def __init__(self, exc):
        self.exc = exc

    def write(self, text):
        raise self.exc

    def flush(self):
        raise self.exc


@pytest.mark.parametrize("exc", [RuntimeError(KANARIE), ValueError(KANARIE), BrokenPipeError()])
def test_say_swallows_any_stderr_failure(monkeypatch, exc):
    monkeypatch.setattr(sys, "stderr", BrokenStderr(exc))
    cli._say("tidyfold: x\n")


# ------------------------------------------------------------------ pins from the fix2 sweep


class RecordingStderr:
    def __init__(self):
        self.calls = []

    def write(self, text):
        self.calls.append(("write", text))

    def flush(self):
        self.calls.append(("flush",))


def test_stderr_writes_then_flushes(monkeypatch):
    fake = RecordingStderr()
    monkeypatch.setattr(sys, "stderr", fake)
    cli._stderr("tidyfold: x\n")
    assert fake.calls == [("write", "tidyfold: x\n"), ("flush",)]


def test_private_names_help_text():
    parser = cli.build_parser()
    (action,) = [a for a in parser._actions if "--private-names" in a.option_strings]
    assert action.help == "show placeholders instead of entry names (goes before the command)"


@pytest.mark.parametrize("hook", ["_unraisable", "_thread_hook"])
@pytest.mark.parametrize(
    ("exc_type", "name"), [(ValueError, "ValueError"), (None, "unknown")], ids=["named", "no-type"]
)
def test_exception_hook_texts(capsys, hook, exc_type, name):
    getattr(cli, hook)(argparse.Namespace(exc_type=exc_type))
    assert capsys.readouterr().err == f"tidyfold: internal error ({name})\n"


def test_handled_returns_zero_with_the_system_exit(monkeypatch):
    def leave(args):
        raise SystemExit(3)

    monkeypatch.setattr(cli, "_execute", leave)
    rc, exc = cli._handled(argparse.Namespace())
    assert rc == 0
    assert isinstance(exc, SystemExit)
    assert exc.code == 3


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ([], "tidyfold: data directory unusable: not here\\u{0007}\n"),
        (["--private-names"], "tidyfold: data directory unusable\n"),
    ],
    ids=["plain", "private"],
)
def test_unsafe_data_dir_text(env, monkeypatch, capsys, flags, expected):
    folder, build = env
    pkg, mod = build()

    def unsafe():
        raise paths.UnsafeDataRoot("not here" + chr(7))

    monkeypatch.setattr(cli, "data_dir", unsafe)
    assert main([*flags, "alpha", str(folder), "--confirm"], package=pkg) == 2
    assert capsys.readouterr().err == expected
    assert mod.RECORDS == []


ROOT_REFUSED = "tidyfold: refusing to run as root; run tidyfold as your normal user\n"


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
@pytest.mark.parametrize(
    ("command", "extra"),
    [("alpha", []), ("alpha", ["--confirm"]), ("scan", [])],
    ids=["dry-run", "confirm", "scan"],
)
@pytest.mark.parametrize("target", ["folder", "missing"])
def test_root_is_refused(env, tmp_path, monkeypatch, capsys, flags, command, extra, target):
    """A3f: the lock files are per user, so a root run would hide from the user's runs."""
    _folder, build = env
    pkg, mod = build()
    monkeypatch.setenv("TIDYFOLD_DATA_DIR", str(tmp_path / "new-data"))
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    before = sorted(tmp_path.rglob("*"))
    argv = [*flags, command, str(tmp_path / target), *extra]
    assert main(argv, package=None if command == "scan" else pkg) == 2
    cap = capsys.readouterr()
    assert (cap.out, cap.err) == ("", ROOT_REFUSED)
    assert mod.RECORDS == []
    # no data folder, no lock folder, no lock file: nothing at all was written
    assert sorted(tmp_path.rglob("*")) == before


def test_normal_user_is_not_refused(env, monkeypatch, capsys):
    folder, build = env
    pkg, mod = build()
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1)
    assert main(["alpha", str(folder), "--confirm"], package=pkg) == 0
    assert mod.RECORDS == [(True, True)]
    assert capsys.readouterr().err == ""


def test_busy_plain_text(env, capsys):
    folder, build = env
    pkg, _mod = build()
    with lock.acquire(lock.user_root(), folder):
        assert main(["alpha", str(folder), "--confirm"], package=pkg) == 3
    other = view.View(private=False).escape(os.path.realpath(folder))
    assert capsys.readouterr().err == f"tidyfold: folder is in use by another run: {other}\n"


# ------------------------------------------------------------------ the stderr wall (rev 7)

KAN_HEAD = 'KAN = "zq" + "kanarie"'


def route(body: str, head: str = "") -> str:
    return one_command(body, head=f"{KAN_HEAD}\n{head}")


WALL_ROUTES = {
    "logging-warning": route("logging.warning(KAN)\nreturn 0", "import logging"),
    "logging-exception": route(
        "try:\n    raise ValueError(KAN)\nexcept ValueError:\n    logging.exception(KAN)\nreturn 0",
        "import logging",
    ),
    "basic-config": route(
        'logging.basicConfig()\nlogging.getLogger("x").error(KAN)\nreturn 0', "import logging"
    ),
    "warnings-warn": route("warnings.warn(KAN)\nreturn 0", "import warnings"),
    "atexit-warning": route(
        "atexit.register(lambda: warnings.warn(KAN))\nreturn 0", "import atexit, warnings"
    ),
    "late-thread-warning": route(
        "def late():\n    time.sleep(0.5)\n    warnings.warn(KAN)\n"
        "threading.Thread(target=late).start()\nreturn 0",
        "import threading, time, warnings",
    ),
    "dunder-stderr": route(
        'sys.__stderr__.write(KAN + "\\n")\nsys.__stderr__.flush()\nreturn 0', "import sys"
    ),
    "traceback-print": route(
        "try:\n    raise ValueError(KAN)\nexcept ValueError:\n    traceback.print_exc()\nreturn 0",
        "import traceback",
    ),
    "os-write": route("os.write(2, KAN.encode())\nreturn 0", "import os"),
    "child-stderr": route(
        'subprocess.run(["/bin/sh", "-c", \'echo "$1" >&2\', "sh", KAN], check=True)\nreturn 0',
        "import subprocess",
    ),
    "del-warning-at-shutdown": route(
        "return 0",
        "import warnings\n\n\nclass Boom:\n    def __del__(self):\n"
        "        warnings.warn(KAN)\n\n\nKEEP = Boom()",
    ),
    "leaked-open-file": route('globals()["KEEP"] = open("%TMP%/" + KAN + ".txt", "w")\nreturn 0'),
}


def run_alpha_py(tmp_path, monkeypatch, src, flags, *, dev=False, python_flags=()):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": src.replace("%TMP%", str(tmp_path))})
    argv = [sys.executable, *(["-X", "dev"] if dev else []), *python_flags]
    argv += ["-c", CALL_RUN_ARGV, pkg.__name__, *flags, "alpha"]
    return run_group(argv, env=child_env(tmp_path))


@pytest.mark.parametrize("dev", [False, True], ids=["default", "dev"])
@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
@pytest.mark.parametrize("name", sorted(WALL_ROUTES))
def test_run_walls_stderr(tmp_path, monkeypatch, name, flags, dev):
    rc, out, err = run_alpha_py(tmp_path, monkeypatch, WALL_ROUTES[name], flags, dev=dev)
    assert (rc, err) == (0, "")
    assert "kanarie" not in out


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_run_still_prints_own_lines(tmp_path, monkeypatch, flags):
    src = route("raise ValueError(KAN)")
    rc, out, err = run_alpha_py(tmp_path, monkeypatch, src, flags)
    assert (rc, out) == (1, "")
    assert err == "tidyfold: internal error (ValueError)\n"


def test_stderr_writes_all_bytes(monkeypatch):
    chunks = []

    def short_write(fd, data):
        assert fd == 99
        part = bytes(data[:3])
        chunks.append(part)
        return len(part)

    monkeypatch.setattr(cli, "_real_err", 99)
    monkeypatch.setattr(cli, "os", SimpleNamespace(write=short_write))
    for text in ["tidyfold: internal error (X)\n", "a" + chr(0xDCFF) + "b"]:
        chunks.clear()
        cli._stderr(text)
        assert b"".join(chunks) == text.encode("utf-8", "backslashreplace")
        assert len(chunks) > 1
    calls = []
    monkeypatch.setattr(cli, "_real_err", -1)
    monkeypatch.setattr(cli, "os", SimpleNamespace(write=lambda fd, data: calls.append(fd)))
    cli._stderr("tidyfold: x\n")
    assert calls == []


CHILD_COPY = route(
    "code = \"import os, sys\\ntry:\\n    os.write(int(sys.argv[1]), b'x')\\n"
    "except OSError as e:\\n    print('errno', e.errno)\\n\"\n"
    "r = subprocess.run([sys.executable, '-c', code, str(cli._real_err)],\n"
    "                   close_fds=False, capture_output=True)\n"
    "sys.stdout.write(r.stdout.decode())\n"
    "return 0",
    "import subprocess, sys\nfrom tidyfold import cli",
)


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_child_cannot_use_the_private_copy(tmp_path, monkeypatch, flags):
    rc, out, err = run_alpha_py(tmp_path, monkeypatch, CHILD_COPY, flags)
    assert (rc, out, err) == (0, "errno 9\n", "")


def run_through_sh(tmp_path, monkeypatch, src, redirect, flags=()):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": src.replace("%TMP%", str(tmp_path))})
    argv = ["/bin/sh", "-c", f'exec "$@" {redirect}', "sh", sys.executable]
    argv += ["-c", CALL_RUN_ARGV, pkg.__name__, *flags, "alpha"]
    return run_group(argv, env=child_env(tmp_path))


CLOSED_STDERR_OK = route(
    'f = open("%TMP%/out.txt", "w")\n'
    "print(f.fileno() != 2)\n"
    "os.write(2, KAN.encode())\n"
    "f.close()\n"
    "return 0",
    "import os",
)


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_run_with_closed_stderr(tmp_path, monkeypatch, flags):
    rc, out, _err = run_through_sh(tmp_path, monkeypatch, CLOSED_STDERR_OK, "2>&-", flags)
    assert (rc, out) == (0, "True\n")
    assert (tmp_path / "out.txt").read_text() == ""


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_run_with_closed_stderr_still_fails_quietly(tmp_path, monkeypatch, flags):
    src = route("raise ValueError(KAN)")
    rc, out, _err = run_through_sh(tmp_path, monkeypatch, src, "2>&-", flags)
    assert (rc, out) == (1, "")


CHILD_INHERITS_FD2 = route(
    "code = (\n"
    "    'import os, sys\\n'\n"
    "    'f = open(sys.argv[2], \"w\")\\n'\n"
    "    'print(f.fileno() != 2)\\n'\n"
    "    'try:\\n'\n"
    "    '    os.write(2, sys.argv[1].encode())\\n'\n"
    "    'except OSError:\\n'\n"
    "    '    pass\\n'\n"
    "    'f.close()\\n'\n"
    ")\n"
    'r = subprocess.run([sys.executable, "-c", code, KAN, "%TMP%/child.txt"],\n'
    "                   stdout=subprocess.PIPE)\n"
    "sys.stdout.write(r.stdout.decode())\n"
    "return r.returncode",
    "import subprocess, sys",
)


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_child_gets_its_own_fd2_when_stderr_is_closed(tmp_path, monkeypatch, flags):
    rc, out, _err = run_through_sh(tmp_path, monkeypatch, CHILD_INHERITS_FD2, "2>&-", flags)
    assert (rc, out) == (0, "True\n")
    assert (tmp_path / "child.txt").read_text() == ""


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_user_error_with_closed_stderr_exits_2(tmp_path, monkeypatch, flags):
    src = route("raise view.UserError(KAN)", "from tidyfold import view")
    rc, out, _err = run_through_sh(tmp_path, monkeypatch, src, "2>&-", flags)
    assert (rc, out) == (2, "")


def test_help_goes_to_stdout_through_run(tmp_path):
    code = "from tidyfold import cli\ncli.run(['--help'])\n"
    rc, out, err = run_python(code, env=child_env(tmp_path))
    assert (rc, err) == (0, "")
    assert out.startswith("usage: tidyfold ")


STREAM_BODY = route(
    "def attempt(fd):\n"
    "    try:\n"
    "        os.write(fd, KAN.encode())\n"
    "    except OSError as e:\n"
    "        return e.errno\n"
    "    return None\n"
    "w1 = attempt(1)\n"
    "w0 = attempt(0)\n"
    "if w0 != errno.EBADF:\n"
    "    return 7\n"
    '_closed = os.environ.get("STDOUT_CLOSED") == "1"\n'
    "if _closed and w1 != errno.EBADF:\n"
    "    return 8\n"
    "return 0 if cli._real_err >= 3 else 9",
    "import errno, os\nfrom tidyfold import cli",
)


@pytest.mark.parametrize(
    ("redirect", "stdout_closed"),
    [("<&-", False), (">&- 0</dev/null", True), ("<&- >&-", True)],
    ids=["stdin-closed", "stdout-closed", "both-closed"],
)
def test_private_copy_is_above_the_standard_streams(tmp_path, monkeypatch, redirect, stdout_closed):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": STREAM_BODY})
    argv = ["/bin/sh", "-c", f'exec "$@" {redirect}', "sh", sys.executable]
    argv += ["-c", CALL_RUN_ARGV, pkg.__name__, "alpha"]
    env = child_env(tmp_path, STDOUT_CLOSED="1" if stdout_closed else "0")
    rc, out, err = run_group(argv, env=env)
    assert (rc, err) == (0, "")
    if not stdout_closed:
        assert out == "zq" + "kanarie"


def one_module(source: str, tmp_path, monkeypatch, *flags):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": source})
    return run_group(
        [sys.executable, "-c", CALL_RUN_ARGV, pkg.__name__, *flags, "alpha"],
        env=child_env(tmp_path),
    )


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_run_hides_registration_error(tmp_path, monkeypatch, flags):
    src = KAN_HEAD + "\n\n\ndef register(sub):\n    raise RuntimeError(KAN)\n"
    rc, out, err = one_module(src, tmp_path, monkeypatch, *flags)
    assert (rc, out) == (1, "")
    assert err == "tidyfold: internal error (RuntimeError)\n"


REGISTER_EXIT = [("256", 1), ("True", 1), ("KAN", 1), ("3", 3), ("None", 0)]


@pytest.mark.parametrize(("value", "code"), REGISTER_EXIT, ids=[v for v, _ in REGISTER_EXIT])
def test_run_checks_registration_exit(tmp_path, monkeypatch, value, code):
    src = f"{KAN_HEAD}\n\n\ndef register(sub):\n    raise SystemExit({value})\n"
    rc, out, err = one_module(src, tmp_path, monkeypatch)
    assert (rc, out) == (code, "")
    assert err == ("tidyfold: internal error (SystemExit)\n" if code == 1 else "")


FIXED_ARGPARSE = "tidyfold: invalid arguments (see tidyfold --help)\n"
MUTATING_ALPHA = (
    KAN_HEAD
    + """


def register(sub):
    p = sub.add("alpha", mutating=True, help="x", sample=lambda d: [["alpha"]], shows_names=False)
    p.set_defaults(func=lambda args: 0)
"""
)


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
@pytest.mark.parametrize(
    "argv",
    [
        ["--zqkanarie" + chr(27), "alpha", "x"],
        ["alpha", "x", "--zqkanarie" + chr(27)],
        ["zqkanarie" + chr(27)],
        ["alpha", "x", "--confirm=zqkanarie"],
    ],
    ids=["before-command", "after-command", "unknown-command", "subparser"],
)
def test_argparse_error_fixed_text(tmp_path, monkeypatch, flags, argv):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": MUTATING_ALPHA})
    full = [sys.executable, "-c", CALL_RUN_ARGV, pkg.__name__, *flags, *argv]
    rc, out, err = run_group(full, env=child_env(tmp_path))
    assert (rc, out, err) == (2, "", FIXED_ARGPARSE)


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
@pytest.mark.parametrize(
    "value", ["256", "-1", "True", "False", "'x'", "None"], ids=lambda v: v.strip("'")
)
def test_exit_value_domain_return_rejected(tmp_path, monkeypatch, flags, value):
    src = route(f"return {value}")
    rc, out, err = run_alpha_py(tmp_path, monkeypatch, src, flags)
    assert (rc, out) == (1, "")
    assert err == "tidyfold: internal error (bad exit value)\n"


@pytest.mark.parametrize("value", ["0", "1", "255"])
def test_exit_value_domain_return_passes(tmp_path, monkeypatch, value):
    rc, out, err = run_alpha_py(tmp_path, monkeypatch, route(f"return {value}"), [])
    assert (rc, out, err) == (int(value), "", "")


@pytest.mark.parametrize(
    ("value", "code"), [("0", 0), ("3", 3), ("255", 255), ("None", 0)], ids=lambda v: str(v)
)
def test_exit_value_domain_system_exit_passes(tmp_path, monkeypatch, value, code):
    rc, out, err = run_alpha_py(tmp_path, monkeypatch, route(f"raise SystemExit({value})"), [])
    assert (rc, out, err) == (code, "", "")


@pytest.mark.parametrize("value", ["256", "-1", "True"])
def test_exit_value_domain_system_exit_rejected(tmp_path, monkeypatch, value):
    rc, out, err = run_alpha_py(tmp_path, monkeypatch, route(f"raise SystemExit({value})"), [])
    assert (rc, out) == (1, "")
    assert err == "tidyfold: internal error (SystemExit)\n"


# ------------------------------------------------------------------ fixed texts in private mode (rev 7)

FAIL_KINDS = {
    "target": ("target folder unusable", "cannot use target folder ", 2),
    "datadir": ("data directory unusable", "data directory unusable: ", 2),
    "busy": ("folder is in use by another run", "folder is in use by another run: ", 3),
    "lock-error": ("lock error", "lock file unusable: ", 2),
    "lock-dir": ("lock error", "lock folder unusable: ", 2),
}


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
@pytest.mark.parametrize("kind", sorted(FAIL_KINDS))
def test_private_fail_texts(env, tmp_path, monkeypatch, capsys, kind, flags):
    folder, build = env
    pkg, mod = build()
    sub = folder / (KANARIE + "-dir")
    sub.mkdir()
    private_text, plain_prefix, code = FAIL_KINDS[kind]
    target = sub
    if kind == "target":
        target = tmp_path / (KANARIE + "-gone")
        (tmp_path / "ln").symlink_to(target)
        target = tmp_path / "ln"
    elif kind == "datadir":

        def unsafe():
            raise paths.UnsafeDataRoot(KANARIE)

        monkeypatch.setattr(cli, "data_dir", unsafe)
    elif kind == "lock-error":
        st = os.stat(sub)
        lock.lock_dir(lock.user_root())
        (lock.user_root() / lock.lock_name((st.st_dev, st.st_ino))).symlink_to(sub)
    elif kind == "lock-dir":
        (lock.user_root() / "runs").mkdir()
        (lock.user_root() / "runs" / "locks").symlink_to(sub)
    argv = [*flags, "alpha", str(target), "--confirm"]
    if kind == "busy":
        with lock.acquire(lock.user_root(), sub):
            assert main(argv, package=pkg) == code
    else:
        assert main(argv, package=pkg) == code
    err = capsys.readouterr().err
    assert mod.RECORDS == []
    if flags:
        assert err == f"tidyfold: {private_text}\n"
    else:
        assert err.startswith(f"tidyfold: {plain_prefix}")
        assert err.endswith("\n")
        assert err.count("\n") == 1


@pytest.mark.parametrize(
    ("make", "private_text"),
    [
        (lambda: view.UserError(KANARIE), "the command was refused"),
        (lambda: config.ConfigError(KANARIE), "settings are not valid"),
    ],
    ids=["user-error", "config-error"],
)
@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_user_error_private_text(env, capsys, make, private_text, flags):
    folder, pkg = hook_raising(env, make)
    assert main([*flags, "alpha", str(folder)], package=pkg) == 2
    err = capsys.readouterr().err
    assert err == (f"tidyfold: {private_text}\n" if flags else f"tidyfold: {KANARIE}\n")


def test_private_text_is_read_from_the_class(env, capsys):
    def make():
        e = view.UserError(KANARIE)
        e.private_text = KANARIE
        return e

    folder, pkg = hook_raising(env, make)
    assert main(["--private-names", "alpha", str(folder)], package=pkg) == 2
    assert capsys.readouterr().err == "tidyfold: the command was refused\n"


_NON_UTF8_ENV = {
    "LC_ALL": "C",
    "LANG": "C",
    "PYTHONCOERCECLOCALE": "0",
    "PYTHONUTF8": "0",
}


def test_emit_utf8_regardless_of_locale():
    env = child_env(**_NON_UTF8_ENV)
    env.pop("PYTHONIOENCODING", None)
    a_uml = chr(0xE4)
    rc, out, err = run_python("from tidyfold import cli; cli.emit({'n': chr(0xE4)})", env=env)
    assert rc == 0, err
    assert a_uml.encode("utf-8") in out.encode("utf-8", "surrogateescape")
    # null control: the same environment cannot print the character, so it is really non-UTF-8
    rc, _out, _err = run_python("print(chr(0xE4))", env=env)
    assert rc != 0


def test_emit_bytes_exact(capfdbinary):
    cli.emit({"b": 1, "a": chr(0xE4)})
    assert capfdbinary.readouterr().out == b'{"a": "\xc3\xa4", "b": 1}\n'


LOCK_ERRORS = [
    (
        lock.LockBusy("/elsewhere"),
        3,
        "folder is in use by another run: /elsewhere",
        "folder is in use by another run",
    ),
    (lock.LockError("own lock file lost"), 2, "own lock file lost", "lock error"),
    (
        lock.BadTarget("cannot use target folder x"),
        2,
        "cannot use target folder x",
        "target folder unusable",
    ),
]


@pytest.mark.parametrize(("exc", "code", "plain", "private"), LOCK_ERRORS)
@pytest.mark.parametrize("flags", [[], ["--private-names"]], ids=["plain", "private"])
@pytest.mark.parametrize("confirm", [["--confirm"], []], ids=["confirm", "dry"])
def test_lock_errors_inside_a_command(env, capsys, exc, code, plain, private, flags, confirm):
    folder, build = env
    pkg, mod = build()

    def hook(args):
        raise exc

    mod.HOOK[0] = hook
    assert main([*flags, "alpha", str(folder), *confirm], package=pkg) == code
    shown = private if flags else plain
    assert capsys.readouterr().err == f"tidyfold: {shown}\n"
    assert MUTATING.get() is False
    assert probe_free(folder) if confirm else lock_files() == []


@pytest.mark.parametrize("flags", [[], ["--private-names"]], ids=["plain", "private"])
@pytest.mark.parametrize("confirm", [["--confirm"], []], ids=["confirm", "dry"])
def test_empty_target_is_refused(env, tmp_path, monkeypatch, capsys, flags, confirm):
    """T31: "" must not become the current folder."""
    folder, build = env
    pkg, mod = build()
    monkeypatch.chdir(folder)
    assert main([*flags, "alpha", "", *confirm], package=pkg) == 2
    assert capsys.readouterr().err == "tidyfold: no target folder given\n"
    assert mod.RECORDS == []
    assert lock_files() == []


KEEP_STATE = one_command(
    'f = open("%TMP%/state.json", "w")\n'
    "try:\n"
    '    cli.emit({"a": 1})\n'
    "finally:\n"
    "    f.close()\n"
    "return 0",
    head="from tidyfold import cli",
)


@pytest.mark.parametrize(
    "redirect", ["<&- >&- 2>&-", ">&- 2>&-", "<&- >&-", ">&-"], ids=["all", "12", "01", "1"]
)
def test_json_never_lands_in_a_state_file(tmp_path, monkeypatch, redirect):
    """Row 15: fds 0 to 2 closed at start."""
    run_through_sh(tmp_path, monkeypatch, KEEP_STATE, redirect)
    assert (tmp_path / "state.json").read_text() == ""
