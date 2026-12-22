"""Review and answers (A14): the one merge of planned rows and the user's answers.

`effective_rows` is the only reader of rows for everyone after `plan`. Every destination, planned
or answered, passes `destination` again, so a list that changed cannot leave a stale folder in a
row. `check` adds what the folder says now: a vanished or changed entry is "stale", a name
already taken is a collision. Neither is ever movable.

`review` writes `private/review.json` for the user to edit (only `to`) and keeps a copy of what
it wrote, so `answer --from-file` stores exactly the fields the user changed.
"""

import argparse
import hashlib
import json
import os
import stat
import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import ClassVar

from tidyfold import (
    approve,
    cli,
    collision,
    datafs,
    folders,
    names,
    paths,
    plan,
    protect,
    strictjson,
    taxonomy,
    view,
)
from tidyfold import run as runs

_SKIP = "skip"
_EXAMPLES = 5
_FILE_LIMIT = 1 << 20
_FILE = "review.json"
_SENT = "review.sent.json"


class ReviewError(view.UserError):
    private_text: ClassVar[str] = "the answer or the review file is not valid"


class TooDeep(ReviewError):
    private_text: ClassVar[str] = "folders below max_depth are not sorted; this comes in Release 2"


Lists = tuple[Sequence[taxonomy.Category], Mapping[str, Sequence[taxonomy.Category]]]


def _lists(run: runs.Run) -> Lists:
    return taxonomy.load(run.root, run.effective), runs.subcategories(run)


def destination(folder: str, rel: str, lists: Lists) -> str | None:
    """The list spelling of `rel` if it is a destination for entries of `folder`, else None."""
    found = taxonomy.valid_target(rel, *lists)
    if found is None:
        return None
    return found if names.key(found.rpartition("/")[0]) == names.key(folder) else None


def _destinations(folder: str, lists: Lists) -> list[str]:
    base, subs = lists
    cats = base
    if folder:
        cats = next((c for f, c in subs.items() if names.key(f) == names.key(folder)), ())
    prefix = f"{folder}/" if folder else ""
    return [prefix + c.name for c in cats] + [taxonomy.catch_all(folder)]


def _invalid(folder: str, lists: Lists, where: str = "") -> ReviewError:
    valid = ", ".join(_destinations(folder, lists))
    return ReviewError(f"{where}not a destination here; valid folders: {valid}")


def _asked(row: plan.Row, reason: str) -> plan.Row:
    return replace(row, dst=None, how="ask", sure=False, reason=reason)


def _merged(row: plan.Row, answer: runs.EntryAnswer | None, lists: Lists) -> plan.Row:
    if answer is not None:
        if answer.action == "open":  # still a row here: it could not be opened
            return _asked(row, "cannot_open")
        if answer.action == _SKIP:
            row = replace(row, how=_SKIP, sure=True, reason="")
        else:
            # a folder only ever moves as one piece, however the user named its destination
            whole = row.whole or row.kind == "dir"
            row = replace(row, dst=answer.dst, how="manual", sure=True, whole=whole, reason="")
    if row.dst is None:
        return row
    dst = destination(row.folder, row.dst, lists)
    if dst is not None:
        return replace(row, dst=dst)
    if row.how == _SKIP:
        return replace(row, dst=None)
    return _asked(row, "invalid_destination")


def _openable(run: runs.Run, root_fd: int, row: plan.Row) -> bool:
    """The entry is a folder `plan` may look into, as it is now. Its age does not count."""
    parent, _, name = row.src.rpartition("/")
    try:
        fd = folders.dir_chain(root_fd, parent)
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            verdict = protect.protection(
                fd,
                name,
                st,
                root_dev=os.fstat(root_fd).st_dev,
                extra=run.effective.values["protect_extra"],
                young_seconds=0,
                now=time.time(),
            )
        finally:
            os.close(fd)
    except (OSError, folders.FolderRefused):
        return False
    return stat.S_ISDIR(st.st_mode) and verdict.klass == protect.Klass.FREE


def _opened(run: runs.Run, rows: Sequence[plan.Row], answers: Mapping) -> set[int]:
    """The numbers of the rows whose `open` answer holds, so that the row drops out.

    A folder that is protected, a link or moved as a whole, also one that became so after the
    answer, stays an entry and keeps its row.
    """
    root_fd = folders.open_root(run.target, run.key)
    try:
        return {
            row.n
            for row in rows
            if (found := answers.get((row.src, row.dev, row.ino))) is not None
            and found.action == "open"
            and not row.whole
            and _openable(run, root_fd, row)
        }
    finally:
        os.close(root_fd)


def effective_rows(run: runs.Run, include_done: bool = False) -> list[plan.Row]:
    """Planned rows with the last answer of each entry applied; opened folders drop out.

    Without `include_done` no moved rows (an undone one is offered again), and of two rows for
    one path only the newer one: the other entry is not there any more.
    """
    answers = runs.entry_answers(run)
    lists = _lists(run)
    rows = plan.rows(run)
    if not include_done:
        journal = run.read_journal()
        newest = {row.src: row.n for row in rows}  # `plan.rows` is ordered by n
        rows = [r for r in rows if r.n == newest[r.src] and plan.state(r, journal) != "moved"]
    opened = _opened(run, rows, answers)
    return [
        _merged(row, answers.get((row.src, row.dev, row.ino)), lists)
        for row in rows
        if row.n not in opened
    ]


def movable(row: plan.Row) -> bool:
    return row.dst is not None and row.how not in ("ask", _SKIP)


def list_hash(run: runs.Run, rows: Sequence[plan.Row]) -> str:
    """One hash over the digests of `rows`, whatever their order."""
    text = "\n".join(sorted(approve.digest(run, row) for row in rows))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def _current(root_fd: int, row: plan.Row) -> bool:
    """The entry is still the one the row was planned for."""
    parent, _, name = row.src.rpartition("/")
    try:
        fd = folders.dir_chain(root_fd, parent)
        try:
            st = os.stat(name, dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)
    except (OSError, folders.FolderRefused):
        return False
    return plan.same_identity(row, st)


def _listing(root_fd: int, rel: str) -> list[str] | None:
    """Names in the destination folder; a missing one is empty, one that cannot be entered None."""
    try:
        fd = folders.dir_chain(root_fd, rel)
        try:
            return os.listdir(fd)
        finally:
            os.close(fd)
    except FileNotFoundError:
        return []
    except (OSError, folders.FolderRefused):
        return None


def check(run: runs.Run) -> list[tuple[plan.Row, str]]:
    """Each effective row with its problem: "", "stale", "blocked" or a collision."""
    rows = effective_rows(run)
    root_fd = folders.open_root(run.target, run.key)
    try:
        problems = ["" if _current(root_fd, row) else "stale" for row in rows]
        going: dict[str, list[int]] = {}
        for i, row in enumerate(rows):
            if movable(row) and not problems[i]:
                going.setdefault(names.key(row.dst), []).append(i)
        for group in going.values():
            listed = _listing(root_fd, rows[group[0]].dst)
            keys = [names.key(rows[i].src.rpartition("/")[2]) for i in group]
            for at, i in enumerate(group):
                if listed is None:
                    problems[i] = "blocked"
                    continue
                found = collision.resolve(rows[i], listed, set(keys[:at] + keys[at + 1 :]))
                problems[i] = "" if found == "ok" else found
    finally:
        os.close(root_fd)
    return list(zip(rows, problems, strict=True))


def ready_rows(checked: Sequence[tuple[plan.Row, str]]) -> list[plan.Row]:
    """What may be approved: movable and without a problem."""
    return [row for row, problem in checked if movable(row) and not problem]


# -- the review file -------------------------------------------------------------------------


def _private(run: runs.Run, name: str) -> PurePosixPath:
    return run.rel / "private" / name


def _to(row: plan.Row) -> str | None:
    return _SKIP if row.how == _SKIP else row.dst


def _file_row(row: plan.Row, problem: str) -> dict:
    return {
        "n": row.n,
        "src": row.src,
        "kind": row.kind,
        "level": row.level,
        "folder": row.folder,
        "to": _to(row),
        "how": row.how,
        "pct": row.pct,
        "sure": row.sure,
        "whole": row.whole,
        "reason": row.reason,
        "problem": problem,
    }


def _json_bytes(obj: object) -> bytes:
    """Readable JSON; a character that could mislead in an editor stays an escape."""
    text = json.dumps(obj, ensure_ascii=False, indent=1)
    return "".join(
        c if c == "\n" or names.safe_text(c) else json.dumps(c)[1:-1] for c in text
    ).encode("utf-8")


def _write_files(run: runs.Run, checked: Sequence[tuple[plan.Row, str]]) -> None:
    rows = [_file_row(row, problem) for row, problem in checked]
    try:
        datafs.atomic_write(run.root, _private(run, _SENT), _json_bytes(rows))
        datafs.atomic_write(run.root, _private(run, _FILE), _json_bytes(rows))
    except (OSError, ValueError) as e:
        raise ReviewError("cannot write the review file") from e


def _summary(run: runs.Run, checked: Sequence[tuple[plan.Row, str]], shown: view.View) -> dict:
    destinations: dict[str, dict] = {}
    attention = []
    totals = dict.fromkeys(("rows", "unsure", "asking", "suspicious", "colliding", "stale"), 0)
    totals["rows"] = len(checked)
    totals["skipped"] = sum(row.how == _SKIP for row, _ in checked)
    for row, problem in sorted(checked, key=lambda c: c[0].n):
        name = shown.for_claude(row.src)
        skipped = row.how == _SKIP
        if row.dst is not None and not skipped:
            box = destinations.setdefault(
                row.dst, {"to": row.dst, "count": 0, "sure": 0, "examples": []}
            )
            box["count"] += 1
            box["sure"] += row.sure
            if len(box["examples"]) < _EXAMPLES:
                box["examples"].append(name)
        flags = {
            "asking": not skipped and (row.how == "ask" or row.dst is None),
            "unsure": not skipped and not row.sure,
            "suspicious": not skipped and row.reason == "suspicious",
            "stale": problem == "stale",
            "colliding": problem not in ("", "stale"),
        }
        for key, hit in flags.items():
            totals[key] += hit
        if any(flags.values()):
            item = {"n": row.n, "name": name, "to": row.dst, "pct": row.pct, "reason": row.reason}
            if problem:
                item["problem"] = problem
            if problem == "stale":
                item["hint"] = "run plan again"
            attention.append(item)
    ready = ready_rows(checked)
    return {
        "id": run.id,
        "totals": totals,
        "destinations": [destinations[d] for d in sorted(destinations)],
        "attention": attention,
        "ready": len(ready),
        "hash": list_hash(run, ready),
        "file": str(run.root / _private(run, _FILE)),  # to open and edit
    }


def _load(args: argparse.Namespace) -> runs.Run:
    try:
        root = cli.data_dir()
    except paths.UnsafeDataRoot as e:
        raise ReviewError("data directory unusable") from e
    run = runs.load(root, args.run)
    runs.use_view(args, run)
    return run


def _review(args: argparse.Namespace) -> int:
    run = _load(args)
    with plan.hold(run):
        checked = check(run)
        _write_files(run, checked)
        cli.emit(_summary(run, checked, args.view))
    return 0


# -- answers ---------------------------------------------------------------------------------


def _row(run: runs.Run, n: int) -> plan.Row:
    found = next((r for r in effective_rows(run) if r.n == n), None)
    if found is None:
        raise ReviewError("there is no open row with this number")
    return found


def _may_open(run: runs.Run, row: plan.Row) -> None:
    """Judged on the entry as it is now, by the population `plan` uses."""
    root_fd = folders.open_root(run.target, run.key)
    try:
        items = plan.entries(run, root_fd, row.folder).items
    finally:
        os.close(root_fd)
    item = next((i for i in items if i.src == row.src), None)
    if (
        item is None
        or item.kind != "dir"
        or not plan.same_identity(row, item.st)
        or item.whole  # protected units and links too
    ):
        raise ReviewError(
            "this folder cannot be opened: it is protected, a link, in the cloud, "
            "moved as a whole or changed since planning"
        )


def _answer_row(run: runs.Run, args: argparse.Namespace) -> dict:
    row = _row(run, args.row)
    if (args.whole or args.open) and row.kind != "dir":
        raise ReviewError("--whole and --open are for folders only")
    dst = None
    if args.to is not None:
        lists = _lists(run)
        dst = destination(row.folder, args.to, lists)
        if dst is None:
            raise _invalid(row.folder, lists)
    if args.open:
        _may_open(run, row)
        action = "open"
    elif args.skip:
        action = _SKIP
    else:
        action = "whole" if args.whole else "to"
    runs.record_entry(run, row.src, row.dev, row.ino, action, dst)
    return {"n": row.n, "name": args.view.for_claude(row.src), "action": action, "to": dst}


def _read_json(path: str, what: str) -> object:
    """A regular file of at most 1 MiB, strictly parsed."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ReviewError(f"{what} is not a regular file")
            with os.fdopen(fd, "rb", closefd=False) as f:
                data = f.read(_FILE_LIMIT + 1)
        finally:
            os.close(fd)
        if len(data) > _FILE_LIMIT:
            raise ReviewError(f"{what} is too large")
        return strictjson.loads(data)
    except ReviewError:
        raise
    except (OSError, ValueError) as e:
        raise ReviewError(f"cannot read {what}") from e


def _answer_folder(run: runs.Run, args: argparse.Namespace) -> dict:
    lists = _lists(run)
    folder = taxonomy.valid_target(args.folder, *lists)
    if folder is None or folder == taxonomy.catch_all(folder.rpartition("/")[0]):
        raise ReviewError("--folder is not a category folder of the lists")
    if len(folder.split("/")) >= run.effective.values["max_depth"]:
        raise TooDeep("this folder is at max_depth; deeper levels come in Release 2")
    cats = taxonomy.parse(_read_json(args.subcategories, "the subcategory file"), run.effective)
    runs.record_subcategories(run, folder, cats)
    return {"folder": folder, "subcategories": [c.name for c in cats]}


def _same(a: object, b: object) -> bool:
    """Equal as JSON: `1`, `1.0` and `true` are three different values."""
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def _from_file(run: runs.Run) -> dict:
    """Every changed `to` of `private/review.json`; all are checked before the first is stored."""
    try:
        edited_data = datafs.read(run.root, _private(run, _FILE))
        sent_data = datafs.read(run.root, _private(run, _SENT))
        if edited_data is None or sent_data is None:
            raise ReviewError("there is no review file; run review first")
        edited = strictjson.loads(edited_data[0])
        written = strictjson.loads(sent_data[0])
    except ReviewError:
        raise
    except (OSError, ValueError) as e:
        raise ReviewError("cannot read the review file") from e
    if not isinstance(edited, list) or len(edited) != len(written):
        raise ReviewError("rows were added or removed; only the field `to` may be changed")
    rows = {row.n: row for row in effective_rows(run)}
    lists = _lists(run)
    answers = []
    for new, old in zip(edited, written, strict=True):
        where = f"row {old['n']}: "
        if (
            not isinstance(new, dict)
            or new.keys() != old.keys()
            or not _same({**new, "to": None}, {**old, "to": None})
        ):
            raise ReviewError(f"{where}only the field `to` may be changed")
        to = new["to"]
        if _same(to, old["to"]):
            continue
        row = rows.get(old["n"])
        if row is None:  # a number is never used twice, so the row of `n` is the one reviewed
            raise ReviewError(f"{where}the plan changed; run review again")
        if to == _SKIP:
            answers.append((row, _SKIP, None))
            continue
        dst = destination(row.folder, to, lists) if isinstance(to, str) else None
        if dst is None:
            raise _invalid(row.folder, lists, where)
        answers.append((row, "to", dst))
    for row, action, dst in answers:
        runs.record_entry(run, row.src, row.dev, row.ino, action, dst)
    return {"answered": len(answers)}


def _shape(args: argparse.Namespace) -> None:
    """Exactly one way of answering per call."""
    row_only = (args.to is not None, args.skip, args.whole, args.open)
    if args.row is not None:
        to, skip, whole, opened = row_only
        ok = args.subcategories is None and (
            (to and not skip and not opened) or (skip + opened == 1 and not to and not whole)
        )
    elif args.folder is not None:
        ok = args.subcategories is not None and not any(row_only)
    else:
        ok = args.subcategories is None and not any(row_only)
    if not ok:
        raise ReviewError(
            "use --row N with --to DEST, --skip, --whole --to DEST or --open; "
            "--folder REL with --subcategories FILE; or --from-file"
        )


def _answer(args: argparse.Namespace) -> int:
    _shape(args)
    run = _load(args)
    with plan.hold(run):
        if args.row is not None:
            done = _answer_row(run, args)
        elif args.folder is not None:
            done = _answer_folder(run, args)
        else:
            done = _from_file(run)
        cli.emit({"id": run.id, **done})
    return 0


def _sample(folder: Path, *last: str) -> list[list[str]]:
    return [
        ["categories", "--init", "de"],
        ["start", str(folder), "--set", "young_seconds=0"],
        ["plan", "{run}"],
        list(last),
    ]


def register(reg) -> None:
    p = reg.add(
        "review",
        mutating=False,
        help="show where the entries of a run would go",
        sample=lambda d: _sample(d, "review", "{run}"),
        shows_names=True,
    )
    p.add_argument("run")
    p.set_defaults(func=_review)

    p = reg.add(
        "answer",
        mutating=False,
        help="decide a row, approve subcategories or read the edited review file",
        sample=lambda d: _sample(d, "answer", "{run}", "--row", "1", "--skip"),
        shows_names=True,
    )
    p.add_argument("run")
    way = p.add_mutually_exclusive_group(required=True)
    way.add_argument("--row", type=int, metavar="N")
    way.add_argument("--folder", metavar="REL")
    way.add_argument("--from-file", action="store_true")
    p.add_argument("--to", metavar="DEST")
    p.add_argument("--skip", action="store_true")
    p.add_argument("--whole", action="store_true")
    p.add_argument("--open", action="store_true")
    p.add_argument("--subcategories", metavar="FILE")
    p.set_defaults(func=_answer)
