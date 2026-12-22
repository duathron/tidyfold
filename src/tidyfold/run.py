"""Runs (A3a): the only reader and writer of the state files in `runs/<id>/`.

`run.json` holds no entry name and no path and is written last: a folder without it is not a run.
Everything that names something lives in `private/`. `load` checks the settings and the target
folder again; `load_for_undo` reads only `run.json` and `private/target.json`, so no setting, list
or protection rule can stop an undo.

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
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from typing import ClassVar

from tidyfold import cli, config, datafs, ledger, names, paths, protect, strictjson, taxonomy, view

_ID = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9a-f]{4}")
_FORMAT = 1
_ACTIONS = ("to", "skip", "whole", "open")
_WITH_DST = ("to", "whole")

_NO_RUN = "there is no usable run with this id"
_DAMAGED = "a state file of the run is damaged or from another version"
_STALE_ROWS = "the plan was made with another version or other settings; run plan again"
_NOT_SAVED = "cannot write the state of the run"
_BAD_ANSWER = "the answer is not valid"


class RunError(view.UserError):
    private_text: ClassVar[str] = "the run state is not usable"


@dataclass(frozen=True)
class EntryAnswer:
    action: str
    dst: str | None


def _open_kept(root: Path, rel: PurePosixPath, binding: str) -> ledger.Ledger:
    """Open a ledger that must never be set aside."""
    _read_ledger(root, rel, binding, _DAMAGED)
    try:
        return ledger.open(root, rel, binding)
    except (ledger.LedgerError, ValueError, OSError) as e:
        raise RunError(_DAMAGED) from e


def _read_ledger(root: Path, rel: PurePosixPath, binding: str, foreign: str) -> list[dict]:
    """The entries, without any write; a missing file is empty."""
    try:
        seen = ledger.read(root, rel)
    except (ledger.LedgerError, ValueError, OSError) as e:
        raise RunError(_DAMAGED) from e
    if seen is None:
        return []
    if seen.binding != binding:
        raise RunError(foreign)
    return seen.entries


@dataclass(frozen=True)
class Bare:
    """What undo may know about a run."""

    root: Path
    id: str
    rel: PurePosixPath
    target: str
    key: tuple[int, int]
    private: bool

    def _file(self, name: str) -> PurePosixPath:
        return self.rel / "private" / name

    def open_journal(self) -> ledger.Ledger:
        return _open_kept(self.root, self._file("journal.jsonl"), f"journal:{self.id}")

    def read_journal(self) -> list[dict]:
        rel = self._file("journal.jsonl")
        return _read_ledger(self.root, rel, f"journal:{self.id}", _DAMAGED)


@dataclass(frozen=True)
class Run(Bare):
    effective: config.Effective

    def open_answers(self) -> ledger.Ledger:
        return _open_kept(self.root, self._file("answers.jsonl"), f"answers:{self.id}")

    def read_answers(self) -> list[dict]:
        rel = self._file("answers.jsonl")
        return _read_ledger(self.root, rel, f"answers:{self.id}", _DAMAGED)

    def _rows_binding(self) -> str:
        return ledger.binding(self.effective, f"rows:{self.id}")

    def open_rows(self) -> ledger.Ledger:
        try:
            return ledger.open(self.root, self._file("rows.jsonl"), self._rows_binding())
        except (ledger.LedgerError, ValueError, OSError) as e:
            raise RunError(_DAMAGED) from e

    def read_rows(self) -> list[dict]:
        rel = self._file("rows.jsonl")
        return _read_ledger(self.root, rel, self._rows_binding(), _STALE_ROWS)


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
        record = {"path": target, "dev": key[0], "ino": key[1]}
        _write_json(root, rel / "private" / "target.json", record)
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


def load_for_undo(root: Path, run_id: str) -> Bare:
    """The run as `run.json` and `private/target.json` say; nothing else is read or judged."""
    if not _ID.fullmatch(run_id):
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
    record = _read_object(root, rel / "private" / "target.json", {"path", "dev", "ino"})
    path, dev, ino = record["path"], record["dev"], record["ino"]
    if type(path) is not str or not os.path.isabs(path) or type(dev) is not int:
        raise RunError(_DAMAGED)
    if type(ino) is not int:
        raise RunError(_DAMAGED)
    return Bare(root, run_id, rel, path, (dev, ino), head["private_names"])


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
    if key != bare.key:
        raise RunError("the target folder of the run was replaced by another one")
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
