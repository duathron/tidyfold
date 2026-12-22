"""Effective settings: defaults -> user file -> overrides, validated and hashed."""

import hashlib
import json
import os
import re
import stat
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import ClassVar

from tidyfold import strictjson
from tidyfold.view import UserError


class ConfigError(UserError):
    private_text: ClassVar[str] = "settings are not valid"


@dataclass(frozen=True)
class Spec:
    default: object
    kind: str
    lo: int | None = None
    hi: int | None = None
    choices: tuple | None = None
    pattern: str | None = None
    item_kind: str | None = None


DEFAULTS: Mapping[str, Spec] = MappingProxyType(
    {
        "model": Spec("pplx-decider", "str"),
        "keepalive": Spec("30m", "str", pattern=r"[1-9][0-9]{0,5}[smh]"),
        "min_ollama": Spec("0.40.15", "str", pattern=r"[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,6}"),
        "threshold_level1": Spec(70, "int", 0, 100),
        "threshold_sublevel": Spec(75, "int", 0, 100),
        "threshold_clarity": Spec(70, "int", 0, 100),
        "max_depth": Spec(4, "int", 1, 4),
        "fill_threshold": Spec(50, "int", 1, 100000),
        "max_options": Spec(26, "int", 2, 26),
        "min_description_words": Spec(5, "int", 1, 100),
        "excerpt_chars": Spec(300, "int", 0, 4000),
        "young_seconds": Spec(120, "int", 0, 86400),
        "calibration_mode": Spec("advisory", "str", choices=("advisory",)),
        "calibration_set_size": Spec(20, "int", 5, 1000),
        "calibration_max_wrong": Spec(1, "int", 0, 1000),
        "protect_extra": Spec((), "list", item_kind="str"),
        "ollama_port": Spec(11434, "int", 1, 65535),
    }
)


@dataclass(frozen=True)
class Effective:
    values: Mapping
    overrides: Mapping
    hash: str


def _validate(key: str, spec: Spec, v: object) -> object:
    if spec.kind == "int":
        if type(v) is not int:
            raise ConfigError(f"{key}: must be an integer")
        if not spec.lo <= v <= spec.hi:
            raise ConfigError(f"{key}: must be between {spec.lo} and {spec.hi}")
        return v
    if spec.kind == "str":
        if not isinstance(v, str) or not v:
            raise ConfigError(f"{key}: must be a non-empty string")
        if spec.choices is not None and v not in spec.choices:
            raise ConfigError(f"{key}: must be one of {list(spec.choices)} (others: Release 2)")
        if spec.pattern is not None and not re.fullmatch(spec.pattern, v, re.ASCII):
            raise ConfigError(f"{key}: invalid format {v!r}")
        return v
    if spec.kind == "list":
        if not isinstance(v, list | tuple):
            raise ConfigError(f"{key}: must be a list")
        for item in v:
            if not isinstance(item, str) or not item:
                raise ConfigError(f"{key}: items must be non-empty strings")
        return tuple(v)
    raise AssertionError(spec.kind)


def _read_regular(path: Path) -> bytes:
    """The bytes of a regular file; a link is not followed and a FIFO does not block."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as f:
            return f.read()
    finally:
        os.close(fd)


def _read_file(user_file: Path) -> dict:
    try:
        obj = strictjson.loads(_read_regular(user_file))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as e:
        raise ConfigError(f"{user_file}: cannot read settings: {type(e).__name__}") from e
    if not isinstance(obj, dict):
        raise ConfigError(f"{user_file}: root must be a JSON object")
    return obj


def effective(user_file: Path | None, overrides: Mapping[str, object]) -> Effective:
    values: dict[str, object] = {k: s.default for k, s in DEFAULTS.items()}
    sources: list[tuple[str, Mapping]] = []
    if user_file is not None:
        sources.append((str(user_file), _read_file(user_file)))
    sources.append(("overrides", overrides))
    for label, src in sources:
        for key, v in src.items():
            spec = DEFAULTS.get(key)
            if spec is None:
                raise ConfigError(f"{key}: unknown setting (in {label})")
            try:
                values[key] = _validate(key, spec, v)
            except ConfigError as e:
                raise ConfigError(f"{e} (in {label})") from e
    digest = hashlib.sha256(
        json.dumps(values, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    ov = {k: values[k] for k in overrides}
    return Effective(MappingProxyType(dict(values)), MappingProxyType(ov), digest)


def load(root: Path, overrides: Mapping[str, object]) -> Effective:
    """The settings of the data directory `root`; the one caller of `effective` in the package.

    Errors name the file as `data/config.json`, never by its absolute path.
    """
    path = root / "data" / "config.json"
    try:
        return effective(path, overrides)
    except ConfigError as e:
        raise ConfigError(str(e).replace(str(path), "data/config.json")) from None
