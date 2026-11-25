"""CLI with derived subcommand registration and runtime `mutating` enforcement."""

import argparse
import contextvars
import importlib
import pkgutil
import sys
from dataclasses import dataclass
from types import ModuleType

import tidyfold

_SKIP = {"__main__", "cli"}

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


def main(argv: list[str] | None = None, package: ModuleType | None = None) -> int:
    args = build_parser(package).parse_args(sys.argv[1:] if argv is None else argv)
    token = MUTATING.set(args._command.mutating)
    try:
        return args.func(args)
    finally:
        MUTATING.reset(token)
