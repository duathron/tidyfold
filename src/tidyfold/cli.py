"""CLI with derived subcommand registration and runtime `mutating` enforcement."""

import argparse
import contextlib
import contextvars
import importlib
import logging
import os
import pkgutil
import sys
import threading
import warnings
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
            parser.add_argument("target", type=Path, help="folder to change")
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


def build_parser(package: ModuleType | None = None) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tidyfold")
    parser.add_argument("--version", action="version", version=f"tidyfold {tidyfold.__version__}")
    parser.add_argument(
        "--private-names",
        action="store_true",
        help="show placeholders instead of entry names (goes before the command)",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    _register_all(package or tidyfold, sub)
    return parser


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
    with lock.acquire(root, args.target) as held:
        args.target = Path(held.target)
        token = MUTATING.set(True)
        try:
            yield held
        finally:
            MUTATING.reset(token)


def _stderr(text: str) -> None:
    """The only writer the error handler uses."""
    sys.stderr.write(text)
    sys.stderr.flush()


def _say(text: str) -> None:
    with contextlib.suppress(BaseException):
        _stderr(text)


def _show_warning(message, category, filename, lineno, file=None, line=None) -> None:
    _say(f"tidyfold: warning ({category.__name__})\n")


def _unraisable(unraisable) -> None:
    _say(f"tidyfold: internal error ({getattr(unraisable.exc_type, '__name__', 'unknown')})\n")


def _thread_hook(args) -> None:
    _say(f"tidyfold: internal error ({getattr(args.exc_type, '__name__', 'unknown')})\n")


class _LogSink(logging.Handler):
    """Process-lifetime `logging` sink: the level name only, never the message."""

    def emit(self, record: logging.LogRecord) -> None:
        _say(f"tidyfold: log message hidden ({record.levelname})\n")


def _install_hooks() -> None:
    sys.unraisablehook = _unraisable
    threading.excepthook = _thread_hook
    warnings.showwarning = _show_warning
    logging.lastResort = _LogSink(logging.WARNING)
    logging.raiseExceptions = False


@contextlib.contextmanager
def _fixed_output() -> Iterator[None]:
    old = (
        sys.unraisablehook,
        threading.excepthook,
        warnings.showwarning,
        logging.lastResort,
        logging.raiseExceptions,
    )
    _install_hooks()
    try:
        with warnings.catch_warnings():
            warnings.showwarning = _show_warning
            yield
    finally:
        (
            sys.unraisablehook,
            threading.excepthook,
            warnings.showwarning,
            logging.lastResort,
            logging.raiseExceptions,
        ) = old


def _fail(args: argparse.Namespace, message: str, code: int) -> int:
    _stderr(f"tidyfold: {args.view.escape(message)}\n")
    return code


def _execute(args: argparse.Namespace) -> int:
    command = args.tidyfold_command
    if command.mutating:
        try:
            real, _key = lock.resolve(args.target)
        except lock.BadTarget as e:
            if args.view.private:
                return _fail(args, "target folder unusable", 2)
            return _fail(args, str(e), 2)
        args.target = Path(real)
    root = None
    if command.mutating and args.confirm:
        try:
            root = data_dir()
        except paths.UnsafeDataRoot as e:
            return _fail(args, f"data directory unusable: {e}", 2)
    with contextlib.ExitStack() as stack:
        try:
            args.lock = stack.enter_context(mutating(command, args, root))
        except lock.LockBusy as e:
            if args.view.private:
                return _fail(args, "folder is in use by another run", 3)
            return _fail(args, f"folder is in use by another run: {e.other}", 3)
        except lock.LockError as e:
            if args.view.private:
                return _fail(args, "lock error", 2)
            return _fail(args, str(e), 2)
        return args.func(args)


def _handled(args: argparse.Namespace) -> tuple[int, SystemExit | None]:
    """Run the command; every failure becomes a fixed-text line, never a message or traceback."""
    try:
        try:
            rc = _execute(args)
            if not isinstance(rc, int):
                _stderr("tidyfold: internal error (bad exit value)\n")
                return 1, None
            return rc, None
        except SystemExit as e:
            if e.code is None or isinstance(e.code, int):
                return 0, e
            _stderr("tidyfold: internal error (SystemExit)\n")
            return 1, None
        except KeyboardInterrupt:
            _stderr("tidyfold: interrupted\n")
            return 130, None
        except view.UserError as e:
            return _fail(args, str(e), 2), None
        except Exception as e:  # noqa: BLE001 - fixed text only, by design
            _stderr(f"tidyfold: internal error ({type(e).__name__})\n")
            return 1, None
    except BaseException:  # noqa: BLE001 - the handler itself must never fail loudly
        _say("tidyfold: internal error\n")
        return 1, None


def main(argv: list[str] | None = None, package: ModuleType | None = None) -> int:
    args = build_parser(package).parse_args(sys.argv[1:] if argv is None else argv)
    args.view = view.View(private=args.private_names)
    with _fixed_output():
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
    """Process entry point: fixed-text hooks stay installed until the interpreter exits."""
    _install_hooks()
    try:
        code = main(argv, package)
    finally:
        # shutdown prints the path of a leaked open file, also when the command exits itself
        warnings.simplefilter("ignore", ResourceWarning)
    sys.exit(code)
