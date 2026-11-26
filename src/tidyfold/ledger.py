"""Append-only JSON-lines ledger in the data directory (D14)."""

import hashlib
import json
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from tidyfold import config, datafs


class LedgerError(Exception):
    pass


def _reject(name: str) -> None:
    raise ValueError(f"non-finite constant {name}")


def _finite(s: str) -> float:
    f = float(s)
    if f in (float("inf"), float("-inf")):
        raise ValueError("float overflow")
    return f


def _loads(raw: bytes) -> object:
    return json.loads(raw.decode("utf-8"), parse_constant=_reject, parse_float=_finite)


def code_hash(pkg_dir: Path | None = None) -> str:
    base = pkg_dir if pkg_dir is not None else Path(__file__).parent
    files = sorted(
        (p.relative_to(base).as_posix(), p)
        for p in base.rglob("*.py")
        if p.is_file() and "__pycache__" not in p.relative_to(base).parts
    )
    h = hashlib.sha256()
    for rel, p in files:
        content = p.read_bytes()
        h.update(f"{rel}\0{len(content)}\0".encode())
        h.update(content)
    return h.hexdigest()


def binding(effective: config.Effective, scope: str, code: str | None = None) -> str:
    c = code if code is not None else code_hash()
    return hashlib.sha256(f"{c}\0{effective.hash}\0{scope}".encode()).hexdigest()


def _encode(obj: dict) -> bytes:
    return (
        json.dumps(
            obj, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode("ascii")
        + b"\n"
    )


def _header(binding: str) -> bytes:
    return _encode({"binding": binding, "format": 1})


def _parse(rel: PurePosixPath, data: bytes) -> tuple[dict | None, list[dict], int]:
    """Return (header or None, entries, good_len); good_len ends at the last newline."""
    good_len = data.rfind(b"\n") + 1
    first = data.find(b"\n")
    if first < 0:
        return None, [], good_len
    header: dict | None
    try:
        h = _loads(data[:first])
    except (ValueError, RecursionError):
        h = None
    if (
        isinstance(h, dict)
        and type(h.get("format")) is int
        and h["format"] == 1
        and type(h.get("binding")) is str
    ):
        header = h
    else:
        header = None
    entries: list[dict] = []
    lines = data[first + 1 : good_len].split(b"\n")[:-1] if good_len > first + 1 else []
    for n, raw in enumerate(lines, start=2):
        try:
            obj = _loads(raw)
        except (ValueError, RecursionError):
            obj = None
        if not isinstance(obj, dict):
            raise LedgerError(f"{rel}: line {n} is not a valid JSON object")
        entries.append(obj)
    return header, entries, good_len


@dataclass
class Ledger:
    root: Path
    rel: PurePosixPath
    binding: str
    entries: list[dict]
    quarantined: Path | None
    identity: tuple[int, int]
    _broken: bool = field(default=False, init=False, repr=False, compare=False)

    def append(self, record: dict) -> None:
        if not isinstance(record, dict):
            raise TypeError("ledger record must be a dict")
        line = _encode(record)
        if self._broken:
            raise LedgerError("ledger needs reopen")
        try:
            datafs.append(self.root, self.rel, line, expect=self.identity)
        except datafs.IdentityChanged as e:
            raise LedgerError("ledger was replaced") from e
        except datafs.HardLinked as e:
            raise LedgerError("ledger file has extra hard links") from e
        except BaseException:
            self._broken = True
            raise
        self.entries.append(json.loads(line))


@dataclass(frozen=True)
class LedgerView:
    binding: str
    entries: list[dict]


def open(root: Path, rel: PurePosixPath, binding: str) -> Ledger:
    got = datafs.read(root, rel)
    quarantined: Path | None = None
    entries: list[dict] = []
    written: datafs.Written | None = None
    if got is not None:
        data = got[0]
        try:
            header, entries, good_len = _parse(rel, data)
        except LedgerError:
            # Body errors only matter when the header matches the caller's binding.
            header, entries, good_len = _header_only(rel, data), None, 0
            if header is not None and header["binding"] == binding:
                raise
        if header is None or header["binding"] != binding:
            quarantined = datafs.move_aside(root, rel, "stale")
            got = None
            entries = []
        elif good_len < len(data):
            written = datafs.atomic_write(root, rel, data[:good_len])
    if got is None:
        written = datafs.atomic_write(root, rel, _header(binding))
    if written is not None:
        identity = written.identity
    else:
        assert got is not None
        identity = got[1]
    return Ledger(root, rel, binding, entries, quarantined, identity)


def _header_only(rel: PurePosixPath, data: bytes) -> dict | None:
    first = data.find(b"\n")
    return _parse(rel, data[: first + 1])[0] if first >= 0 else None


def read(root: Path, rel: PurePosixPath) -> LedgerView | None:
    got = datafs.read(root, rel)
    if got is None:
        return None
    header, entries, _good = _parse(rel, got[0])
    if header is None:
        raise LedgerError(f"{rel}: bad header")
    return LedgerView(header["binding"], entries)
