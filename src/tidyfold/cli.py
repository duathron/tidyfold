"""CLI with derived subcommand registration and runtime `mutating` enforcement."""

import argparse
import contextlib
import contextvars
import importlib
import os
import pkgutil
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType

import tidyfold
from tidyfold import lock, paths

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


class Registry:
    def __init__(self, subparsers, module: str) -> None:
        self._sub = subparsers
        self._module = module
        self.commands: list[Command] = []

    def add(self, name: str, *, mutating: bool, help: str) -> argparse.ArgumentParser:
        command = Command(name, self._module, mutating)
        self.commands.append(command)
        parser = self._sub.add_parser(name, help=help)
        parser.set_defaults(_command=command)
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


def _fail(message: str, code: int) -> int:
    print(f"tidyfold: {message}", file=sys.stderr)
    return code


def main(argv: list[str] | None = None, package: ModuleType | None = None) -> int:
    args = build_parser(package).parse_args(sys.argv[1:] if argv is None else argv)
    command = args._command
    if command.mutating:
        try:
            real, _key = lock.resolve(args.target)
        except lock.BadTarget as e:
            return _fail(str(e), 2)
        args.target = Path(real)
    root = None
    if command.mutating and args.confirm:
        try:
            root = data_dir()
        except paths.UnsafeDataRoot as e:
            return _fail(f"data directory unusable: {e}", 2)
    with contextlib.ExitStack() as stack:
        try:
            args.lock = stack.enter_context(mutating(command, args, root))
        except lock.LockBusy as e:
            return _fail(f"folder is in use by another run: {e.other}", 3)
        except lock.LockError as e:
            return _fail(str(e), 2)
        return args.func(args)
