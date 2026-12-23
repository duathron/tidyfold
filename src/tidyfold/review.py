"""Review and answers (A14): the one merge of planned rows and the user's answers.

`effective_rows` is the only reader of rows for everyone after `plan`. Every destination, planned
or answered, passes `destination` again, so a list that changed cannot leave a stale folder in a
row, and every row is joined with `plan.entries` of its level by exact name and identity. What
is wrong is written into the row (`problem`), and `movable` is false for it, so no caller can
overlook it. `check` adds the collisions.

`review` writes `private/review.json` for the user to edit (only `to`) and a copy, both with one
token. `answer --from-file` stores exactly the fields that differ from the copy and writes both
again. A file that is not, value for value, what was written last is unread: nothing answers,
approves or writes over it. `--from-file` takes it if the token fits, `--discard-edits` sets it
aside.
"""

import argparse
import hashlib
import json
import os
import secrets
import stat
from collections import Counter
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
_BOM = b"\xef\xbb\xbf"
_DST_PROTECTED = "destination_protected"
_COLLISIONS = ("blocked", "exists", "same_target", "into_itself", "already_there", _DST_PROTECTED)
_WAYS = "correct the file and run `answer RUN --from-file` again, or `review RUN --discard-edits`"
_EDITED = (
    "private/review.json has edits that were not read; run `answer RUN --from-file` to store "
    "them, or `review RUN --discard-edits` to set the file aside"
)
_UNREADABLE = "private/review.json cannot be read; " + _WAYS
_DROP = "run `review RUN --discard-edits` and then `plan RUN`"
_UNDO_ROW = (
    "put back its `to` and run `answer RUN --from-file` again, or run "
    "`review RUN --discard-edits` and then `plan RUN`"
)
_FOREIGN = (
    "private/review.json is not the file written last (an older copy, or its counterpart is "
    "missing or damaged); run `review RUN --discard-edits` to set it aside, then edit the new one"
)
_NO_FILE = "there is no review file; run `review RUN`"
_NO_FILE_HALF_READ = "there is no review file; run `review RUN --discard-edits`"
_READING = "reading"  # key of the copy while `--from-file` stores what the file says
_HALF_READ = (
    "an `answer RUN --from-file` did not take the whole file; run it again, or run "
    "`review RUN --discard-edits`"
)


class ReviewError(view.UserError):
    private_text: ClassVar[str] = "the answer or the review file is not valid"


class TooDeep(ReviewError):
    private_text: ClassVar[str] = "folders below max_depth are not sorted; this comes in Release 2"


class UnreadEdits(ReviewError):
    """The file of the user would be lost or passed over; each kind says what to do."""

    def __init__(self) -> None:
        super().__init__(type(self).private_text)


class EditedFile(UnreadEdits):
    private_text: ClassVar[str] = _EDITED


class HalfRead(UnreadEdits):
    private_text: ClassVar[str] = _HALF_READ


class UnreadableFile(UnreadEdits):
    private_text: ClassVar[str] = _UNREADABLE


class ForeignFile(UnreadEdits):
    private_text: ClassVar[str] = _FOREIGN


class CopyBlocked(ReviewError):
    private_text: ClassVar[str] = (
        "private/review.sent.json is not a file; rename it, then run `review RUN` again"
    )

    def __init__(self) -> None:
        super().__init__(type(self).private_text)


class FileRefused(ReviewError):
    """Something in the edited file cannot be taken."""

    private_text: ClassVar[str] = "the edited review file is not valid; " + _WAYS

    def __init__(self, what: str) -> None:
        super().__init__(f"{what}; {_WAYS}")


class RowOutdated(ReviewError):
    """A changed row of the file is not current."""

    private_text: ClassVar[str] = "a changed row of the edited review file is not current; " + (
        _UNDO_ROW
    )

    def __init__(self, n: int, problem: str) -> None:
        super().__init__(f"row {n} is not current ({problem}); {_UNDO_ROW}")


class HalfReadRowOutdated(RowOutdated):
    """A row that an unfinished `--from-file` changed: no `to` in the file makes it current."""

    private_text: ClassVar[str] = "a row of an unfinished `--from-file` is not current; " + _DROP

    def __init__(self, n: int, problem: str) -> None:
        ReviewError.__init__(self, f"row {n} is not current ({problem}); {_DROP}")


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


def folder_there(run: runs.Run) -> bool:
    """The target folder of the run is there and is still the same object."""
    try:
        os.close(folders.open_root(run.target, run.key))
    except (OSError, folders.FolderRefused):
        return False
    return True


def _exists(root_fd: int, src: str) -> bool:
    parent, _, name = src.rpartition("/")
    try:
        fd = folders.dir_chain(root_fd, parent)
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except (OSError, folders.FolderRefused):
        return True
    return True


def _level(run: runs.Run, root_fd: int, folder: str) -> tuple[plan.Entries, dict[str, plan.Item]]:
    """The population of one level; a level folder that may not be entered has none."""
    try:
        found = plan.entries(run, root_fd, folder)
    except (OSError, folders.FolderRefused):
        found = plan.Entries()
    return found, {item.src: item for item in found.items}


def _place(row: plan.Row, found: plan.Entries, item: plan.Item | None, root_fd: int) -> str | None:
    """What the population says about the row: "", a problem, or None: the folder was entered,
    so its row drops out. `item` is the entry listed under exactly the name of the row."""
    if item is not None:
        return "" if plan.same_identity(row, item.st) else "stale"
    if row.src in found.opened:
        return None if found.opened[row.src] == (row.dev, row.ino) else "stale"
    if row.src in found.left:
        return found.left[row.src]
    if row.src.rpartition("/")[0] in found.walked or not _exists(root_fd, row.src):
        return "gone"
    return "folder_closed"


def _judged(run: runs.Run, pairs: Sequence[tuple[plan.Row, plan.Row]]) -> list[plan.Row]:
    """`pairs` of (planned, merged) rows, each joined with the population of its level."""
    levels: dict[str, tuple[plan.Entries, dict[str, plan.Item]]] = {}
    closed: dict[str, bool] = {}  # destination -> protected now
    out = []
    root_fd = folders.open_root(run.target, run.key)
    try:
        for row, merged in pairs:
            if row.folder not in levels:
                levels[row.folder] = _level(run, root_fd, row.folder)
            found, items = levels[row.folder]
            item = items.get(row.src)
            problem = _place(row, found, item, root_fd)
            if problem is None:
                continue
            if item is not None:  # whether it moves as one piece is said by the entry
                whole = item.whole or (row.kind == "dir" and merged.dst is not None)
                merged = replace(merged, whole=whole)
            if not problem and movable(merged):
                if merged.dst not in closed:
                    closed[merged.dst] = plan.destination_protected(run, root_fd, merged.dst)
                problem = _DST_PROTECTED if closed[merged.dst] else ""
            out.append(replace(merged, problem=problem))
    finally:
        os.close(root_fd)
    return out


def effective_rows(run: runs.Run, include_done: bool = False) -> list[plan.Row]:
    """Planned rows with the last answer of each entry applied, judged by `plan.entries`.

    A row that is not an entry of its level as it was planned carries a `problem` and is not
    movable: "gone" (no such name), "stale" (another or a changed object), "folder_closed" (its
    folder is not entered any more), "destination_protected" (a folder on the way to `dst` is
    protected now) or the reason `plan` leaves the entry out. A folder that is
    entered drops out. Without `include_done` moved rows are left out, and of two rows for one
    path only the newer one counts. A "gone" row is left out if another row stands for the same
    object (dev, ino).

    With `include_done` (for reports only) moved rows are returned unjudged, and if the target
    folder is gone or replaced all rows are, without a problem; `folder_there` says so.
    """
    answers = runs.entry_answers(run)
    lists = _lists(run)
    journal = run.read_journal()
    rows = every = plan.rows(run)
    moved = {row.n for row in rows if plan.state(row, journal) == "moved"}
    if not include_done:
        newest = {row.src: row.n for row in rows}  # `plan.rows` is ordered by n
        rows = [r for r in rows if r.n == newest[r.src] and r.n not in moved]
    merged = [_merged(row, answers.get((row.src, row.dev, row.ino)), lists) for row in rows]
    pairs = [(row, new) for row, new in zip(rows, merged, strict=True) if row.n not in moved]
    if not pairs or (include_done and not folder_there(run)):
        return merged
    judged = _judged(run, pairs)
    # after levels and undo one object has several rows: an old one of them is not "gone"
    there = {(r.dev, r.ino) for r in judged if r.problem != "gone"}
    there |= {(r.dev, r.ino) for r in every if r.n in moved}
    judged = [r for r in judged if r.problem != "gone" or (r.dev, r.ino) not in there]
    done = [new for new in merged if new.n in moved]
    return sorted([*judged, *done], key=lambda row: row.n)


def _outdated(row: plan.Row) -> bool:
    """The row does not stand for its entry, so no answer can be taken for it. A protected
    destination is not that: another answer is the way out."""
    return row.problem not in ("", _DST_PROTECTED)


def movable(row: plan.Row) -> bool:
    return row.dst is not None and row.how not in ("ask", _SKIP) and not row.problem


def list_hash(run: runs.Run, rows: Sequence[plan.Row]) -> str:
    """One hash over the digests of `rows`, whatever their order."""
    text = "\n".join(sorted(approve.digest(run, row) for row in rows))
    return hashlib.sha256(text.encode("ascii")).hexdigest()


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


def check(run: runs.Run) -> list[plan.Row]:
    """The effective rows; a movable one whose name is taken gets that as its problem."""
    rows = effective_rows(run)
    going: dict[str, list[int]] = {}
    for i, row in enumerate(rows):
        if movable(row):
            going.setdefault(names.key(row.dst), []).append(i)
    if not going:
        return rows
    root_fd = folders.open_root(run.target, run.key)
    try:
        for group in going.values():
            listed = _listing(root_fd, rows[group[0]].dst)
            keys = [names.key(rows[i].src.rpartition("/")[2]) for i in group]
            for at, i in enumerate(group):
                if listed is None:
                    rows[i] = replace(rows[i], problem="blocked")
                    continue
                found = collision.resolve(rows[i], listed, set(keys[:at] + keys[at + 1 :]))
                if found != "ok":
                    rows[i] = replace(rows[i], problem=found)
    finally:
        os.close(root_fd)
    return rows


def ready_rows(checked: Sequence[plan.Row]) -> list[plan.Row]:
    """What may be approved."""
    return [row for row in checked if movable(row)]


# -- the review file -------------------------------------------------------------------------


def _private(run: runs.Run, name: str) -> PurePosixPath:
    return run.rel / "private" / name


def _to(row: plan.Row) -> str | None:
    return _SKIP if row.how == _SKIP else row.dst


def _file_row(row: plan.Row) -> dict:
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
        "problem": row.problem,
    }


def _json_bytes(obj: object) -> bytes:
    """Readable JSON; a character that could mislead in an editor stays an escape."""
    text = json.dumps(obj, ensure_ascii=False, indent=1)
    return "".join(
        c if c == "\n" or names.safe_text(c) else json.dumps(c)[1:-1] for c in text
    ).encode("utf-8")


def _write_files(run: runs.Run, checked: Sequence[plan.Row]) -> None:
    content = {"token": secrets.token_hex(16), "rows": [_file_row(row) for row in checked]}
    data = _json_bytes(content)
    try:
        datafs.atomic_write(run.root, _private(run, _SENT), data)
        datafs.atomic_write(run.root, _private(run, _FILE), data)
    except (OSError, ValueError) as e:
        raise ReviewError("cannot write the review file") from e


def _mark_as_being_read(run: runs.Run, sent: dict, changed: set[int]) -> None:
    """The copy gets the key `reading`: the numbers of the rows the file changes.

    While it is there the file counts as unread, whatever it holds, until `--from-file` or
    `review` writes both files again.
    """
    data = _json_bytes({**sent, _READING: sorted(changed)})
    try:
        datafs.atomic_write(run.root, _private(run, _SENT), data)
    except (OSError, ValueError) as e:
        raise ReviewError("cannot write the review file") from e


def _read_review(run: runs.Run, name: str) -> dict | None:
    """One of the two files; None if it is missing, ValueError if it is not of the shape."""
    got = datafs.read(run.root, _private(run, name))
    if got is None:
        return None
    obj = strictjson.loads(got[0].removeprefix(_BOM))  # editors add it; CRLF is JSON blank space
    mark = {_READING} if name == _SENT else set()  # only the copy may carry it
    if (
        not isinstance(obj, dict)
        or obj.keys() - mark != {"token", "rows"}
        or type(obj["token"]) is not str
        or not isinstance(obj["rows"], list)
        or not isinstance(obj.get(_READING, []), list)
        or any(type(n) is not int for n in obj.get(_READING, []))
    ):
        raise ValueError("not a review file")
    return obj


def _same(a: object, b: object) -> bool:
    """Equal as JSON: `1`, `1.0` and `true` are three different values."""
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def _unread(run: runs.Run) -> type[UnreadEdits] | None:
    """Why `review.json` must not be passed over, or None.

    A copy with the mark of an unfinished `--from-file` is reason enough. Else only a missing
    file is no edit.
    """
    try:
        sent = _read_review(run, _SENT)
    except (OSError, ValueError):
        sent = None
    if sent is not None and _READING in sent:
        return HalfRead
    broken = False
    try:
        edited = _read_review(run, _FILE)
    except (OSError, ValueError):
        edited, broken = None, True
    if edited is None and not broken:
        return None
    if sent is None:
        return ForeignFile
    if broken:
        return UnreadableFile
    if edited["token"] != sent["token"]:
        return ForeignFile
    return None if _same(edited, sent) else EditedFile


def refuse_unread_edits(run: runs.Run) -> None:
    found = _unread(run)
    if found is not None:
        raise found


def _summary(run: runs.Run, checked: Sequence[plan.Row], shown: view.View) -> dict:
    destinations: dict[str, dict] = {}
    attention = []
    closed: Counter = Counter()
    kinds = ("rows", "unsure", "asking", "suspicious", "colliding", "stale", "gone")
    totals = dict.fromkeys((*kinds, "folder_closed", "left_out", "skipped"), 0)
    totals["rows"] = len(checked)
    for row in sorted(checked, key=lambda r: r.n):
        if row.problem == "gone":  # nothing to decide any more, only counted
            totals["gone"] += 1
            continue
        if row.problem == "folder_closed":  # one line for the folder, not one for each entry
            totals["folder_closed"] += 1
            closed[row.src.rpartition("/")[0]] += 1
            continue
        name = shown.for_claude(row.src)
        skipped = row.how == _SKIP
        colliding = row.problem in _COLLISIONS
        if row.dst is not None and not skipped and (colliding or not row.problem):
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
            "stale": row.problem == "stale",
            "colliding": colliding,
            "left_out": bool(row.problem) and not colliding and row.problem != "stale",
        }
        totals["skipped"] += skipped
        for key, hit in flags.items():
            totals[key] += hit
        if any(flags.values()):
            item = {"n": row.n, "name": name, "to": row.dst, "pct": row.pct, "reason": row.reason}
            if row.problem:
                item["problem"] = row.problem
            if row.problem == "stale":
                item["hint"] = "run plan again"
            attention.append(item)
    ready = ready_rows(checked)
    return {
        "id": run.id,
        "totals": totals,
        "destinations": [destinations[d] for d in sorted(destinations)],
        "attention": attention,
        "closed": [{"folder": shown.for_claude(f), "rows": n} for f, n in sorted(closed.items())],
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


def _check_copy(run: runs.Run) -> None:
    """`review` could not write over a copy that is no file: say so before anything is moved."""
    try:
        mode = os.lstat(run.root / _private(run, _SENT)).st_mode
    except OSError:
        return
    if not stat.S_ISREG(mode):
        raise CopyBlocked


def _review(args: argparse.Namespace) -> int:
    run = _load(args)
    with plan.hold(run):
        _check_copy(run)
        aside = None
        kept = run.root / _private(run, _FILE)
        discarding = args.discard_edits and _unread(run) is not None
        if discarding and os.path.lexists(kept):
            try:
                aside = datafs.move_aside(run.root, _private(run, _FILE), "discarded")
            except (OSError, ValueError) as e:
                raise ReviewError(
                    "cannot move private/review.json aside; rename it yourself"
                ) from e
        if not discarding:
            refuse_unread_edits(run)
        checked = check(run)
        # saved while the folder was looked at
        if not discarding:
            refuse_unread_edits(run)
        elif os.path.lexists(kept):
            raise _unread(run) or ForeignFile
        _write_files(run, checked)
        done = _summary(run, checked, args.view)
        if aside is not None:
            done["set_aside"] = str(aside)
        cli.emit(done)
    return 0


# -- answers ---------------------------------------------------------------------------------


def _row(run: runs.Run, n: int) -> plan.Row:
    found = next((r for r in effective_rows(run) if r.n == n), None)
    if found is None:
        raise ReviewError("there is no open row with this number")
    if _outdated(found):
        raise ReviewError(
            f"row {n} is not current ({found.problem}); run `plan RUN`, then `review RUN`; a row "
            "that stays like this cannot be answered and is not moved"
        )
    return found


def _may_open(run: runs.Run, row: plan.Row) -> None:
    """Judged on the entry as it is now, by the population `plan` uses."""
    root_fd = folders.open_root(run.target, run.key)
    try:
        items = plan.entries(run, root_fd, row.folder).items
    finally:
        os.close(root_fd)
    item = next((i for i in items if i.src == row.src), None)
    if item is None or item.whole:  # protected units, links and folders moved as one piece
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


def _from_file(run: runs.Run) -> dict:
    """Every `to` of `review.json` that differs from the copy; all are checked, then stored."""
    try:
        edited = _read_review(run, _FILE)
    except (OSError, ValueError) as e:
        found = _unread(run)
        raise (found if found not in (None, HalfRead) else UnreadableFile) from e
    if edited is None:
        raise ReviewError(_NO_FILE if _unread(run) is None else _NO_FILE_HALF_READ)
    try:
        sent = _read_review(run, _SENT)
    except (OSError, ValueError) as e:
        raise ForeignFile from e
    if sent is None or edited["token"] != sent["token"]:
        raise ForeignFile
    if len(edited["rows"]) != len(sent["rows"]):
        raise FileRefused("rows were added or removed; only the field `to` may be changed")
    rows = {row.n: row for row in effective_rows(run)}
    lists = _lists(run)
    answers = []
    # rows an unfinished call changed: what is stored for them may differ from `old`
    pending = frozenset(sent.get(_READING, []))
    changed = set(pending)
    try:
        for new, old in zip(edited["rows"], sent["rows"], strict=True):
            n = old["n"]
            if (
                not isinstance(new, dict)
                or new.keys() != old.keys()
                or not _same({**new, "to": None}, {**old, "to": None})
            ):
                raise FileRefused(f"row {n}: only the field `to` may be changed")
            to = new["to"]
            if n not in changed and _same(to, old["to"]):
                continue
            changed.add(n)
            outdated = HalfReadRowOutdated if n in pending else RowOutdated
            row = rows.get(n)
            if row is None:  # a number is never used twice, so the row of `n` is the one reviewed
                raise outdated(int(n), "the plan changed")
            if _same(to, _to(row)):
                continue
            if _outdated(row):
                raise outdated(row.n, row.problem)
            if to == _SKIP:
                answers.append((row, _SKIP, None))
                continue
            dst = destination(row.folder, to, lists) if isinstance(to, str) else None
            if dst is None:
                raise FileRefused(str(_invalid(row.folder, lists, f"row {row.n}: ")))
            answers.append((row, "to", dst))
    except ReviewError:
        raise
    except (KeyError, TypeError, ValueError) as e:  # the copy is not what `review` wrote
        raise ForeignFile from e
    if changed:
        _mark_as_being_read(run, sent, changed)
    for row, action, dst in answers:
        runs.record_entry(run, row.src, row.dev, row.ino, action, dst)
    checked = check(run)
    try:
        unchanged = _same(_read_review(run, _FILE), edited)
    except (OSError, ValueError):
        unchanged = False
    if unchanged:  # else it was saved again meanwhile and stays unread
        _write_files(run, checked)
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
        if not args.from_file:
            refuse_unread_edits(run)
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
    p.add_argument("--discard-edits", action="store_true", help="move an edited review file aside")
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
