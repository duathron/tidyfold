"""Runs (A3a): the only reader and writer of the state files in `runs/<id>/`.

`run.json` holds no entry name and no path and is written last: a folder without it is not a run.
Everything that names something lives in `private/`. `load` checks the settings and the target
folder again; `load_for_undo` reads only `run.json` and `private/target.json`, so no setting, list
or protection rule can stop an undo.

A device number is not stable: a volume gets another one when it is attached again. The folder of a
run is then still the same one if it has the same inode and the volume is recognised
(`volume.identity`). Every number the run has seen is kept in `target.json`, written before any
record can carry it, and every read of a record turns these numbers, and no other, into the
current one (`_current`). A run that knows its volume takes no folder whose volume shows none.

The answers and the journal are never set aside: a foreign header or a damaged line stops the
command. The rows are planned data: `open_rows` sets rows of another version or other settings
aside (`Ledger.quarantined`), `read_rows` refuses them.

Answers are stored by (src, dev, ino), the last one wins.
"""

import argparse
import json
import os
import re
import secrets
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath
from typing import ClassVar

from tidyfold import (
    cli,
    config,
    datafs,
    ledger,
    names,
    paths,
    protect,
    strictjson,
    taxonomy,
    view,
    volume,
)

_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}")
_FORMAT = 1
_ACTIONS = ("to", "skip", "whole", "open")
_WITH_DST = ("to", "whole")

_NO_RUN = "there is no usable run with this id"
_DAMAGED = "a state file of the run is damaged or from another version"
_STALE_ROWS = "the plan was made with another version or other settings; run plan again"
_NOT_SAVED = "cannot write the state of the run"
_BAD_ANSWER = "the answer is not valid"
_REPLACED = "the target folder of the run was replaced by another one"
_UNKNOWN_VOLUME = "the volume of the target folder could not be recognised as that of the run"


class RunError(view.UserError):
    private_text: ClassVar[str] = "the run state is not usable"


@dataclass(frozen=True)
class EntryAnswer:
    action: str
    dst: str | None


@dataclass(frozen=True)
class _Target:
    """`private/target.json`: `dev` is the number at `start`, `devs` the later ones."""

    path: str
    dev: int
    ino: int
    volume: str | None
    devs: tuple[int, ...]


def _target_file(rel: PurePosixPath) -> PurePosixPath:
    return rel / "private" / "target.json"


def _read_target(root: Path, rel: PurePosixPath) -> _Target:
    record = _read_object(root, _target_file(rel))
    keys = set(record)
    if keys == {"path", "dev", "ino"}:  # a run of before volumes were recognised
        record |= {"volume": None, "devs": []}
    elif keys != {"path", "dev", "ino", "volume", "devs"}:
        raise RunError(_DAMAGED)
    path, known, devs = record["path"], record["volume"], record["devs"]
    if type(path) is not str or not os.path.isabs(path):
        raise RunError(_DAMAGED)
    if known is not None and type(known) is not str:
        raise RunError(_DAMAGED)
    numbers = [record["dev"], record["ino"], *(devs if type(devs) is list else [None])]
    if any(type(n) is not int for n in numbers):
        raise RunError(_DAMAGED)
    return _Target(path, record["dev"], record["ino"], known, tuple(devs))


def _write_target(root: Path, rel: PurePosixPath, target: _Target) -> None:
    _write_json(root, _target_file(rel), asdict(target))


def _look(path: str) -> tuple[tuple[int, int], str | None] | None:
    """(dev, ino) and volume identity of the folder at `path`, both of the same open object."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except (OSError, ValueError):
        return None
    try:
        st = os.fstat(fd)
        return (st.st_dev, st.st_ino), volume.identity(fd)
    finally:
        os.close(fd)


def _real(path: str) -> str | None:
    try:
        return os.path.realpath(path)
    except (OSError, ValueError):
        return None


def _find(
    root: Path, rel: PurePosixPath, target: _Target, at: str | None
) -> tuple[str, tuple[int, int]]:
    """Where the folder of the run is and its (dev, ino) now, as `at` or its stored path shows it.

    The stored path and the number of `start` if neither shows it: the caller's identity check then
    refuses. A new number is stored before it is returned.
    """
    foreign = False
    named = None if at is None else _real(at)
    for path in (named, target.path):
        seen = None if path is None else _look(path)
        if seen is None or seen[0][1] != target.ino:
            continue
        key, found = seen
        same = target.volume is not None and found == target.volume
        if key[0] == target.dev:
            # another volume can get the number; only two known identities can tell
            if same or target.volume is None:
                return path, key
            foreign = True
        elif same:
            if key[0] not in target.devs:
                try:
                    _write_target(root, rel, replace(target, devs=(*target.devs, key[0])))
                except (OSError, ValueError) as e:
                    raise RunError(_NOT_SAVED) from e
            return path, key
        elif path == named:  # the folder the user named
            raise RunError(_UNKNOWN_VOLUME)
    if foreign:
        raise RunError(_UNKNOWN_VOLUME)
    return target.path, (target.dev, target.ino)


def _current(run: "Bare", records: list[dict]) -> list[dict]:
    """The records with every device number this run has had turned into the current one.

    Every record is about an entry on the device of the target (other devices are never entries),
    so its number is one the run has had. Any other number stays as it is and matches nothing.
    """
    target = _read_target(run.root, run.rel)
    old = {target.dev, *target.devs} - {run.key[0]}
    if not old:
        return records
    now = run.key[0]
    return [
        {**r, "dev": now} if type(r.get("dev")) is int and r["dev"] in old else r for r in records
    ]


def _open_kept(run: "Bare", name: str, binding: str) -> ledger.Ledger:
    """Open a ledger that must never be set aside."""
    _read_ledger(run, name, binding, _DAMAGED)
    return _open(run, name, binding)


def _open(run: "Bare", name: str, binding: str) -> ledger.Ledger:
    try:
        book = ledger.open(run.root, run.rel / "private" / name, binding)
    except (ledger.LedgerError, ValueError, OSError) as e:
        raise RunError(_DAMAGED) from e
    book.entries = _current(run, book.entries)  # the file is only ever appended to
    return book


def _read_ledger(run: "Bare", name: str, binding: str, foreign: str) -> list[dict]:
    """The entries, without any write; a missing file is empty."""
    try:
        seen = ledger.read(run.root, run.rel / "private" / name)
    except (ledger.LedgerError, ValueError, OSError) as e:
        raise RunError(_DAMAGED) from e
    if seen is None:
        return []
    if seen.binding != binding:
        raise RunError(foreign)
    return _current(run, seen.entries)


@dataclass(frozen=True)
class Bare:
    """What undo may know about a run."""

    root: Path
    id: str
    rel: PurePosixPath
    target: str
    key: tuple[int, int]
    private: bool

    def open_journal(self) -> ledger.Ledger:
        return _open_kept(self, "journal.jsonl", f"journal:{self.id}")

    def read_journal(self) -> list[dict]:
        return _read_ledger(self, "journal.jsonl", f"journal:{self.id}", _DAMAGED)


@dataclass(frozen=True)
class Run(Bare):
    effective: config.Effective

    def open_answers(self) -> ledger.Ledger:
        return _open_kept(self, "answers.jsonl", f"answers:{self.id}")

    def read_answers(self) -> list[dict]:
        return _read_ledger(self, "answers.jsonl", f"answers:{self.id}", _DAMAGED)

    def _rows_binding(self) -> str:
        return ledger.binding(self.effective, f"rows:{self.id}")

    def open_rows(self) -> ledger.Ledger:
        return _open(self, "rows.jsonl", self._rows_binding())

    def read_rows(self) -> list[dict]:
        return _read_ledger(self, "rows.jsonl", self._rows_binding(), _STALE_ROWS)


def _write_json(root: Path, rel: PurePosixPath, obj: dict) -> None:
    datafs.atomic_write(root, rel, json.dumps(obj, sort_keys=True).encode("ascii"))


def _make_folder(root: Path) -> str:
    """A new, empty `runs/<id>/private/`; returns the id."""
    for _ in range(8):
        run_id = f"{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}-{secrets.token_hex(2)}"
        folder = root / "runs" / run_id
        try:
            os.mkdir(folder, 0o700)
        except FileExistsError:
            continue
        os.mkdir(folder / "private", 0o700)
        return run_id
    raise RunError(_NOT_SAVED)


def create(
    root: Path,
    target: str,
    key: tuple[int, int],
    *,
    overrides: Mapping[str, object],
    private: bool,
) -> Run:
    """A new run for the folder `target` (real path) with the identity `key`."""
    effective = config.load(root, overrides)
    try:
        run_id = _make_folder(root)
        rel = PurePosixPath("runs") / run_id
        seen = _look(target)
        found = seen[1] if seen is not None and seen[0] == key else None
        _write_target(root, rel, _Target(target, key[0], key[1], found, ()))
        _write_json(root, rel / "private" / "overrides.json", dict(effective.overrides))
        view.init_store(root, rel)
        head = {
            "format": _FORMAT,
            "id": run_id,
            "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "private_names": private,
        }
        _write_json(root, rel / "run.json", head)  # last: only now is it a run
    except RunError:
        raise
    except (OSError, ValueError) as e:
        raise RunError(_NOT_SAVED) from e
    return Run(root, run_id, rel, target, key, private, effective)


def _read_object(root: Path, rel: PurePosixPath, keys: set[str] | None = None) -> dict:
    """A state file that must exist and hold one object, with exactly `keys` if given."""
    try:
        got = datafs.read(root, rel)
        obj = None if got is None else strictjson.loads(got[0])
    except (OSError, ValueError) as e:
        raise RunError(_DAMAGED) from e
    if got is None:
        raise RunError(_NO_RUN)
    if not isinstance(obj, dict) or (keys is not None and obj.keys() != keys):
        raise RunError(_DAMAGED)
    return obj


def is_id(name: str) -> bool:
    """Whether `name` can be the id of a run; anything else under `runs/` is not one."""
    return _ID.fullmatch(name) is not None


def load_for_undo(root: Path, run_id: str, at: str | os.PathLike | None = None) -> Bare:
    """The run as `run.json` and `private/target.json` say; nothing else is read or judged.

    `at`: the folder the command names. It finds the target after a replug also when it was
    renamed or its volume is mounted elsewhere.

    `target` of the result is the real path where the folder was found, else the stored path, at
    which the folder is then not (`key` is the number of `start`). It is a path, not a proof:
    open it and compare with `key` before any use.
    """
    if not is_id(run_id):
        raise RunError(_NO_RUN)
    rel = PurePosixPath("runs") / run_id
    head = _read_object(root, rel / "run.json", {"format", "id", "created", "private_names"})
    if (
        type(head["format"]) is not int
        or head["format"] != _FORMAT
        or head["id"] != run_id
        or type(head["created"]) is not str
        or type(head["private_names"]) is not bool
    ):
        raise RunError(_DAMAGED)
    target = _read_target(root, rel)
    path, key = _find(root, rel, target, None if at is None else os.fspath(at))
    return Bare(root, run_id, rel, path, key, head["private_names"])


def load(root: Path, run_id: str) -> Run:
    """The run with its settings as they are now and a target that is still the same folder."""
    bare = load_for_undo(root, run_id)
    overrides = _read_object(root, bare.rel / "private" / "overrides.json")
    effective = config.load(root, overrides)
    real, key = protect.root_ok(
        bare.target,
        data_root=root,
        code_root=cli.CODE_ROOT,
        home=Path.home(),
        env=os.environ,
        extra=effective.values["protect_extra"],
    )
    if key != bare.key:  # the same inode on another device: a volume that is not recognised
        raise RunError(_UNKNOWN_VOLUME if key[1] == bare.key[1] else _REPLACED)
    return Run(root, run_id, bare.rel, real, key, bare.private, effective)


def use_view(args: argparse.Namespace, run: Bare) -> None:
    """Names go out as this run says: private if the run or this call asks for it."""
    try:
        args.view = view.View(private=args.private_names or run.private, store=(run.root, run.rel))
    except (OSError, ValueError) as e:
        raise RunError(_DAMAGED) from e


def _relative(path: object) -> bool:
    return (
        type(path) is str
        and "\0" not in path
        and all(part not in ("", ".", "..") for part in path.split("/"))
    )


def _entry_ok(src: object, dev: object, ino: object, action: object, dst: object) -> bool:
    if not _relative(src) or type(dev) is not int or type(ino) is not int:
        return False
    if action not in _ACTIONS:
        return False
    return _relative(dst) if action in _WITH_DST else dst is None


def _append(run: Run, record: dict) -> None:
    book = run.open_answers()
    try:
        book.append(record)
    except (ledger.LedgerError, ValueError, OSError) as e:
        raise RunError(_NOT_SAVED) from e


def record_entry(
    run: Run, src: str, dev: int, ino: int, action: str, dst: str | None = None
) -> None:
    """Keep the answer for one entry: `to` and `whole` need `dst`, `skip` and `open` take none.

    Whether `dst` is a folder of the lists is the caller's decision (`taxonomy.valid_target`).
    """
    if not _entry_ok(src, dev, ino, action, dst):
        raise RunError(_BAD_ANSWER)
    record = {"type": "entry", "src": src, "dev": dev, "ino": ino, "action": action, "dst": dst}
    _append(run, record)


def _as_objects(categories: Sequence[taxonomy.Category]) -> list[dict]:
    return [{**asdict(c), "extensions": list(c.extensions)} for c in categories]


def record_subcategories(run: Run, folder: str, categories: Sequence[taxonomy.Category]) -> None:
    """Keep the approved subcategories of `folder` (relative to the target)."""
    if not _relative(folder):
        raise RunError(_BAD_ANSWER)
    objects = _as_objects(categories)
    taxonomy.parse(objects, run.effective)
    _append(run, {"type": "subcategories", "folder": folder, "categories": objects})


def _answers(run: Run, kind: str) -> list[dict]:
    """The records of one kind; a record of any other shape stops the command."""
    found = []
    for record in run.read_answers():
        if record.get("type") == "entry":
            fields = ("src", "dev", "ino", "action", "dst")
            ok = record.keys() == {"type", *fields} and _entry_ok(*(record[f] for f in fields))
        elif record.get("type") == "subcategories":
            ok = record.keys() == {"type", "folder", "categories"} and _relative(record["folder"])
        else:
            ok = False
        if not ok:
            raise RunError(_DAMAGED)
        if record["type"] == kind:
            found.append(record)
    return found


def entry_answers(run: Run) -> dict[tuple[str, int, int], EntryAnswer]:
    """(src, dev, ino) -> the last answer for it."""
    return {
        (r["src"], r["dev"], r["ino"]): EntryAnswer(r["action"], r["dst"])
        for r in _answers(run, "entry")
    }


def subcategories(run: Run) -> dict[str, tuple[taxonomy.Category, ...]]:
    """Folder -> its last list; folders with equal `names.key` are one folder."""
    last = {names.key(r["folder"]): r for r in _answers(run, "subcategories")}
    out = {}
    for record in last.values():
        try:
            out[record["folder"]] = taxonomy.parse(record["categories"], run.effective)
        except taxonomy.TaxonomyError as e:
            raise RunError("stored subcategories do not fit the current settings") from e
    return out


def _overrides(items: Sequence[str]) -> dict[str, object]:
    """`KEY=VALUE` items; VALUE is JSON if it parses, else the text itself."""
    out: dict[str, object] = {}
    for item in items:
        key, sep, text = item.partition("=")
        if not sep or not key:
            raise RunError("--set needs KEY=VALUE")
        try:
            out[key] = strictjson.loads(text.encode("utf-8", "surrogateescape"))
        except ValueError:
            out[key] = text
    return out


def _printable(value: object) -> bool:
    if isinstance(value, str):
        return names.safe_text(value)
    if isinstance(value, list | tuple):
        return all(_printable(v) for v in value)
    return True


def _start(args: argparse.Namespace) -> int:
    if args.folder == "":
        raise RunError("no target folder given")
    try:
        root = cli.data_dir()
    except paths.UnsafeDataRoot as e:
        raise RunError("data directory unusable") from e
    overrides = _overrides(args.set)
    if not all(_printable(v) for v in overrides.values()):
        raise RunError("--set values must not hold invisible or control characters")
    effective = config.load(root, overrides)
    real, key = protect.root_ok(
        args.folder,
        data_root=root,
        code_root=cli.CODE_ROOT,
        home=Path.home(),
        env=os.environ,
        extra=effective.values["protect_extra"],
    )
    run = create(root, real, key, overrides=overrides, private=args.private_names)
    cli.emit(
        {
            "id": run.id,
            "private_names": run.private,
            "overrides": dict(run.effective.overrides),
            "settings_hash": run.effective.hash,
        }
    )
    return 0


def register(reg) -> None:
    p = reg.add(
        "start",
        mutating=False,
        help="create a run for a folder",
        sample=lambda d: [["start", str(d), "--set", "young_seconds=0"]],
        shows_names=False,
    )
    p.add_argument("folder")
    p.add_argument(
        "--set",
        action="extend",
        nargs="+",
        default=[],
        metavar="KEY=VALUE",
        help="a setting for this run only",
    )
    p.set_defaults(func=_start)
