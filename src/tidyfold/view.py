"""What Claude sees of an entry name (D8) and who gets the real name back (D9).

Non-private: the name, escaped so no control, bidi or invisible character reaches output.
Private (`--private-names`): a keyed-hash placeholder; the real name is kept only in the
run's `private/` folder. `reveal` is for apply, undo and report, never for Claude.
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import stat
from pathlib import Path, PurePosixPath
from typing import ClassVar

from tidyfold import datafs, names

PLACEHOLDER_RE = re.compile(r"entry-[0-9a-f]{12}")
_KEY_RE = re.compile(r"[0-9a-f]{64}")
_KEY_REL = "private/view-key"
_NAMES_REL = "private/names.json"


class UserError(ValueError):
    """Author-fixed text for the user; never an entry name or file content.

    `private_text` is what private mode prints instead of the message; it is read from the class.
    """

    private_text: ClassVar[str] = "the command was refused"


class PlaceholderCollision(ValueError):
    pass


def _digest(key: bytes, name: str) -> str:
    raw = name.encode("utf-8", "surrogateescape")
    return hmac.new(key, raw, hashlib.sha256).hexdigest()[:12]


def init_store(root: Path, run_rel: PurePosixPath) -> None:
    """Write the run's placeholder key once; the run's `private/` folder must exist."""
    private = root / run_rel / "private"
    try:
        st = os.lstat(private)
    except OSError as e:
        raise ValueError(f"private folder missing: {private}") from e
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"private folder is not a directory: {private}")
    if datafs.read(root, run_rel / _KEY_REL) is None:
        datafs.atomic_write(root, run_rel / _KEY_REL, secrets.token_hex(32).encode("ascii"))


def _load_key(root: Path, run_rel: PurePosixPath) -> bytes:
    got = datafs.read(root, run_rel / _KEY_REL)
    if got is None:
        raise ValueError("view key missing")
    text = got[0].decode("ascii", "replace")
    if not _KEY_RE.fullmatch(text):
        raise ValueError("view key malformed")
    return text.encode("ascii")


def _load_names(root: Path, run_rel: PurePosixPath, key: bytes) -> dict[str, str]:
    got = datafs.read(root, run_rel / _NAMES_REL)
    if got is None:
        return {}
    try:
        obj = json.loads(got[0].decode("utf-8"))
    except (ValueError, RecursionError) as e:
        raise ValueError("placeholder map unreadable") from e
    if not isinstance(obj, dict):
        raise ValueError("placeholder map is not an object")  # noqa: TRY004
    for ph, name in obj.items():
        if not isinstance(name, str) or not PLACEHOLDER_RE.fullmatch(ph):
            raise ValueError("placeholder map entry malformed")
        if ph != "entry-" + _digest(key, name):
            raise ValueError("placeholder map entry does not match its name")
    return obj


class View:
    def __init__(self, *, private: bool, store: tuple[Path, PurePosixPath] | None = None) -> None:
        self._private = private
        self._store = store
        self._map: dict[str, str] = {}
        self._new: dict[str, str] = {}
        if store is None:
            self._key = secrets.token_bytes(32)
        else:
            self._key = _load_key(*store)
            self._map = _load_names(*store, self._key)

    @property
    def private(self) -> bool:
        return self._private

    @property
    def store(self) -> tuple[Path, PurePosixPath] | None:
        return self._store

    def __init_subclass__(cls, **kwargs: object) -> None:
        raise TypeError("View cannot be subclassed")

    def __reduce__(self) -> object:
        raise TypeError("View cannot be pickled or copied")

    def __reduce_ex__(self, protocol: object) -> object:
        raise TypeError("View cannot be pickled or copied")

    def __getstate__(self) -> object:
        raise TypeError("View cannot be pickled or copied")

    def escape(self, text: str) -> str:
        """Plain mode only; injective: backslash first, then each unsafe char as `\\u{hex}`."""
        if self._private:
            raise ValueError("escape is for plain mode")
        doubled = text.replace("\\", "\\\\")
        return "".join(c if names.safe_text(c) else f"\\u{{{ord(c):04x}}}" for c in doubled)

    def for_claude(self, entry: str) -> str:
        """`entry` is the path relative to the target folder, POSIX form."""
        if any(part in ("", ".", "..") for part in entry.split("/")):
            raise ValueError("entry must be a relative path without empty, . or .. parts")
        if not self._private:
            return self.escape(entry)
        ph = "entry-" + _digest(self._key, entry)
        known = self._map.get(ph)
        if known is None:
            self._map[ph] = entry
            self._new[ph] = entry
        elif known != entry:
            raise PlaceholderCollision(ph)
        return ph

    def reveal(self, placeholder: str) -> str:
        if not self._private or self._store is None:
            raise LookupError("no placeholder store")
        if not PLACEHOLDER_RE.fullmatch(placeholder) or placeholder not in self._map:
            raise LookupError("unknown placeholder")
        return self._map[placeholder]

    def save(self) -> None:
        if self._store is None or not self._new:
            return
        root, run_rel = self._store
        merged = _load_names(root, run_rel, self._key)
        for ph, name in self._new.items():
            if merged.get(ph, name) != name:
                raise PlaceholderCollision(ph)
            merged[ph] = name
        data = json.dumps(merged, sort_keys=True).encode("ascii")
        datafs.atomic_write(root, run_rel / _NAMES_REL, data)
        self._map.update(merged)
        self._new.clear()
