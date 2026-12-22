"""CLI with derived subcommand registration and runtime `mutating` enforcement."""

import argparse
import contextlib
import contextvars
import fcntl
import importlib
import json
import os
import pkgutil
import select
import sys
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import NoReturn

import tidyfold
from tidyfold import lock, paths, view

_SKIP = {"__main__", "cli"}

CODE_ROOT = Path(__file__).resolve().parents[2]

MUTATING: contextvars.ContextVar[bool] = contextvars.ContextVar("tidyfold_mutating", default=False)


class NotMutating(RuntimeError):
    """Raised when a user-folder operation runs outside a mutating command."""


def require_mutating() -> None:
    if not MUTATING.get():
        raise NotMutating("operation requires a command registered with mutating=True")


@dataclass(frozen=True)
class Command:
    name: str
    module: str
    mutating: bool
    sample: Callable[[Path], list[list[str]]] | None = field(default=None, compare=False)
    shows_names: bool | None = field(default=None, compare=False)


class Registry:
    def __init__(self, subparsers, module: str) -> None:
        self._sub = subparsers
        self._module = module
        self.commands: list[Command] = []

    def add(
        self,
        name: str,
        *,
        mutating: bool,
        help: str,
        sample: Callable[[Path], list[list[str]]],
        shows_names: bool,
    ) -> argparse.ArgumentParser:
        command = Command(name, self._module, mutating, sample, shows_names)
        self.commands.append(command)
        parser = self._sub.add_parser(name, help=help)
        parser.set_defaults(tidyfold_command=command)
        if mutating:
            parser.add_argument("target", help="folder to change")
            parser.add_argument(
                "--confirm",
                action="store_true",
                help="apply the changes; without it the command only shows what it would do",
            )
        return parser


def _register_all(package: ModuleType, subparsers) -> list[Command]:
    commands: list[Command] = []
    for info in pkgutil.iter_modules(package.__path__):
        if info.name in _SKIP:
            continue
        module = importlib.import_module(f"{package.__name__}.{info.name}")
        register = getattr(module, "register", None)
        if register is None:
            continue
        registry = Registry(subparsers, module.__name__)
        register(registry)
        commands.extend(registry.commands)
    return sorted(commands, key=lambda c: c.name)


def iter_commands(package: ModuleType | None = None) -> list[Command]:
    scratch = argparse.ArgumentParser().add_subparsers()
    return _register_all(package or tidyfold, scratch)


class _Parser(argparse.ArgumentParser):
    """Argument errors print one fixed line: the default message repeats the arguments."""

    def error(self, message: str) -> NoReturn:
        _say("tidyfold: invalid arguments (see tidyfold --help)\n")
        raise SystemExit(2)


def build_parser(package: ModuleType | None = None) -> argparse.ArgumentParser:
    parser = _Parser(prog="tidyfold")
    parser.add_argument("--version", action="version", version=f"tidyfold {tidyfold.__version__}")
    parser.add_argument(
        "--private-names",
        action="store_true",
        help="show placeholders instead of entry names (goes before the command)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _register_all(package or tidyfold, sub)
    return parser


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte to `fd`: a short write continues, a full non-blocking fd is waited on.

    Any other error propagates.
    """
    while data:
        try:
            written = os.write(fd, data)
        except BlockingIOError:
            select.select([], [fd], [])
            continue
        data = data[written:]


def emit(payload: dict) -> None:
    """The one stdout writer: JSON as UTF-8 bytes on fd 1, whatever the locale says.

    No `sys.stdout` buffer is filled, so a failed write leaves nothing for the exit-time flush.

    `ensure_ascii=False` is deliberate: escaping of every char above U+001F is decided once by
    `view` (D8/D9), not by JSON.
    """
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
    _write_all(1, text.encode("utf-8"))


def data_dir() -> Path:
    return paths.ensure_data_root(paths.data_root(os.environ, CODE_ROOT, Path.home()))


@contextlib.contextmanager
def mutating(
    command: Command, args: argparse.Namespace, root: Path | None
) -> Iterator[lock.Lock | None]:
    if not command.mutating or not args.confirm:
        yield None
        return
    assert root is not None
    with lock.acquire(lock.user_root(), args.target) as held:
        args.target = Path(held.target)
        token = MUTATING.set(True)
        try:
            yield held
        finally:
            MUTATING.reset(token)


_real_err: int | None = None  # None: no wall (in-process `main`); -1: stderr was closed at start


def _wall_off_stderr() -> None:
    """Give fd 2 to nobody: only `_stderr` keeps a private, non-inheritable copy."""
    global _real_err
    try:
        _real_err = fcntl.fcntl(2, fcntl.F_DUPFD_CLOEXEC, 3)  # never 0-2: those may be closed
    except OSError:
        _real_err = -1
    null = os.open(os.devnull, os.O_WRONLY)
    os.dup2(null, 2)
    if null != 2:
        os.close(null)
    os.set_inheritable(2, True)


def _occupy_standard_fds() -> None:
    """A closed fd 0 or 1 would go to the next file opened, and `emit` would write JSON into it.

    Read-only, so a write to it fails as it did while closed. fd 2 is `_wall_off_stderr`'s.
    """
    for fd in (0, 1):
        try:
            os.fstat(fd)
        except OSError:
            os.open(os.devnull, os.O_RDONLY)  # takes the lowest free fd, which is `fd`
            os.set_inheritable(fd, True)


def _stderr(text: str) -> None:
    """The only writer the error handler uses."""
    if _real_err is None:
        sys.stderr.write(text)
        sys.stderr.flush()
        return
    data = text.encode("utf-8", "backslashreplace")
    if _real_err >= 0:
        _write_all(_real_err, data)


def _say(text: str) -> None:
    with contextlib.suppress(BaseException):
        _stderr(text)


def _type_name(t: object) -> str:
    return t.__name__ if isinstance(t, type) else "unknown"


def _unraisable(unraisable) -> None:
    _say(f"tidyfold: internal error ({_type_name(unraisable.exc_type)})\n")


def _thread_hook(args) -> None:
    _say(f"tidyfold: internal error ({_type_name(args.exc_type)})\n")


def _valid_exit(value: object) -> bool:
    return type(value) is int and 0 <= value <= 255


def _fail(args: argparse.Namespace, text: str, private_text: str, code: int) -> int:
    """The only place that decides what an error line shows: fixed text in private mode."""
    shown = private_text if args.view.private else args.view.escape(text)
    _stderr(f"tidyfold: {shown}\n")
    return code


def _lock_failure(args: argparse.Namespace, e: Exception) -> int:
    """The one mapping of the errors of `lock`, wherever they are raised."""
    if isinstance(e, lock.LockBusy):
        text = f"folder is in use by another run: {e.other}"
        return _fail(args, text, "folder is in use by another run", 3)
    private_text = "lock error" if isinstance(e, lock.LockError) else "target folder unusable"
    return _fail(args, str(e), private_text, 2)


def _execute(args: argparse.Namespace) -> int:
    # A3f: lock files are per user, so a root run would not see the user's runs. Every command is
    # refused here, before anything is read or written.
    if os.geteuid() == 0:
        text = "refusing to run as root; run tidyfold as your normal user"
        return _fail(args, text, text, 2)
    try:
        return _dispatch(args)
    except (lock.LockBusy, lock.LockError, lock.BadTarget) as e:
        return _lock_failure(args, e)


def _dispatch(args: argparse.Namespace) -> int:
    command = args.tidyfold_command
    if command.mutating:
        if str(args.target) == "":  # before Path("") turns it into the current folder
            text = "no target folder given"
            return _fail(args, text, text, 2)
        real, _key = lock.resolve(Path(args.target))
        args.target = Path(real)
    root = None
    if command.mutating and args.confirm:
        try:
            root = data_dir()
        except paths.UnsafeDataRoot as e:
            return _fail(args, f"data directory unusable: {e}", "data directory unusable", 2)
    with contextlib.ExitStack() as stack:
        args.lock = stack.enter_context(mutating(command, args, root))
        return args.func(args)


def _handled(args: argparse.Namespace) -> tuple[int, SystemExit | None]:
    """Run the command; every failure becomes a fixed-text line, never a message or traceback."""
    try:
        try:
            rc = _execute(args)
            if not _valid_exit(rc):
                _stderr("tidyfold: internal error (bad exit value)\n")
                return 1, None
            return rc, None
        except SystemExit as e:
            if e.code is None or _valid_exit(e.code):
                return 0, e
            _stderr("tidyfold: internal error (SystemExit)\n")
            return 1, None
        except KeyboardInterrupt:
            _stderr("tidyfold: interrupted\n")
            return 130, None
        except view.UserError as e:
            return _fail(args, str(e), type(e).private_text, 2), None
        except Exception as e:  # noqa: BLE001 - fixed text only, by design
            _stderr(f"tidyfold: internal error ({type(e).__name__})\n")
            return 1, None
    except BaseException:  # noqa: BLE001 - the handler itself must never fail loudly
        _say("tidyfold: internal error\n")
        return 1, None


def main(argv: list[str] | None = None, package: ModuleType | None = None) -> int:
    args = build_parser(package).parse_args(sys.argv[1:] if argv is None else argv)
    args.view = view.View(private=args.private_names)
    rc, exit_exc = _handled(args)
    try:
        args.view.save()
    except BaseException as e:  # noqa: BLE001 - save failure is reported, never raised
        _say(f"tidyfold: could not save placeholders ({type(e).__name__})\n")
        if exit_exc is None:
            rc = 1
    if exit_exc is not None:
        raise exit_exc
    return rc


def run(argv: list[str] | None = None, package: ModuleType | None = None) -> NoReturn:
    """Process entry point: stderr belongs to the fixed texts until the interpreter exits."""
    _occupy_standard_fds()
    _wall_off_stderr()
    sys.unraisablehook = _unraisable
    threading.excepthook = _thread_hook
    code: int | None = 1
    try:
        code = main(argv, package)
    except SystemExit as e:
        if e.code is None or _valid_exit(e.code):
            code = e.code
        else:
            _say("tidyfold: internal error (SystemExit)\n")
    except BaseException as e:  # noqa: BLE001 - fixed text only, by design
        _say(f"tidyfold: internal error ({type(e).__name__})\n")
    sys.exit(code)
