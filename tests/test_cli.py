"""Tests for derived CLI registration and runtime `mutating` enforcement."""

import argparse
import ast
import fcntl
import importlib
import logging
import os
import sys
import textwrap
import threading
import warnings
from pathlib import Path
from uuid import uuid4

import pytest
from guards import subpackage_dirs
from subproc import child_env, run_group, run_python

from tidyfold import __version__, cli, lock, paths, view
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


def test_warning_hides_message(env, capsys):
    folder, build = env
    pkg, mod = build()
    mod.HOOK[0] = lambda args: warnings.warn(KANARIE)
    assert main(["alpha", str(folder)], package=pkg) == 0
    assert capsys.readouterr().err == "tidyfold: warning (UserWarning)\n"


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
    with lock.acquire(cli.data_dir(), sub):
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

CALL_MAIN = (
    "import sys, importlib\n"
    "from tidyfold import cli\n"
    "pkg = importlib.import_module(sys.argv[1])\n"
    "sys.exit(cli.main(['alpha'], pkg))\n"
)
CALL_RUN = (
    "import sys, importlib\n"
    "from tidyfold import cli\n"
    "pkg = importlib.import_module(sys.argv[1])\n"
    "cli.run(['alpha'], pkg)\n"
)


@pytest.mark.parametrize("src", [UNRAISABLE, THREAD], ids=["unraisable", "thread"])
def test_hooks_hide_message(tmp_path, monkeypatch, src):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": src})
    rc, _out, err = run_python(CALL_MAIN, pkg.__name__, env=child_env(tmp_path))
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
    assert err == "tidyfold: log message hidden (ERROR)\n"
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
    assert err == "tidyfold: warning (UserWarning)\n"


@pytest.mark.parametrize("flags", MODES, ids=MODE_IDS)
def test_run_hides_late_thread_warning(tmp_path, monkeypatch, flags):
    rc, _out, err = run_alpha(tmp_path, monkeypatch, THREAD_WARN_CMD, flags)
    assert rc == 0
    assert err == "tidyfold: warning (UserWarning)\n"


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


def test_log_sink_uses_level_name_only():
    record = logging.LogRecord("x", 30, "f", 1, "zq" + "kanarie %s", ("a",), None)
    lines = []
    cli._say, saved = lines.append, cli._say
    try:
        cli._LogSink().handle(record)
    finally:
        cli._say = saved
    assert lines == ["tidyfold: log message hidden (WARNING)\n"]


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


def test_bool_exit_value_counts_as_int(tmp_path, monkeypatch, capsys):
    pkg = make_package(tmp_path, monkeypatch, {"alpha": one_command("return True")})
    assert main(["alpha"], package=pkg) is True
    assert capsys.readouterr().err == ""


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
    (cli.data_dir() / name).symlink_to(folder)
    assert main(["--private-names", "alpha", str(folder), "--confirm"], package=pkg) == 2
    assert capsys.readouterr().err == "tidyfold: lock error\n"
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


@pytest.mark.parametrize("flags", [[], ["--private-names"]], ids=["plain", "private"])
def test_unsafe_data_dir_text(env, monkeypatch, capsys, flags):
    folder, build = env
    pkg, mod = build()

    def unsafe():
        raise paths.UnsafeDataRoot("not here" + chr(7))

    monkeypatch.setattr(cli, "data_dir", unsafe)
    assert main([*flags, "alpha", str(folder), "--confirm"], package=pkg) == 2
    assert capsys.readouterr().err == "tidyfold: data directory unusable: not here\\u{0007}\n"
    assert mod.RECORDS == []


def test_busy_plain_text(env, capsys):
    folder, build = env
    pkg, _mod = build()
    with lock.acquire(cli.data_dir(), folder):
        assert main(["alpha", str(folder), "--confirm"], package=pkg) == 3
    other = view.View(private=False).escape(os.path.realpath(folder))
    assert capsys.readouterr().err == f"tidyfold: folder is in use by another run: {other}\n"
