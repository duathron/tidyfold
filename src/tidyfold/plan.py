"""What is to be sorted and where it should go (A12): the only population and the only identity.

`entries` says what belongs to one level: the direct entries of its folder and of every folder the
user answered `open` for, without protected entries and without the category folders of the level.
`plan` writes one row per entry that has no current one, parents' levels first, each appended on
its own, so a stopped run goes on where it was. A row is current while the entry is the same object
(`same_identity`) and the list of its level is unchanged; a new row gets a new number, also after
old rows were set aside. A model that gives no answer writes no row. `state` reads from the journal
whether a row's entry was moved or the move undone.

`entries` also says why a name it saw is not an entry (`left`) and which folders it entered, so
that `review` can judge old rows by this population and by nothing else.

A model that gives no answer to three entries in a row is checked again; while the server is fine,
`plan` goes on, up to ten unanswered entries a call. Entries with fewer failed tries come first, so
later calls reach everything.

Folders are entered only through `folders.dir_chain` and listed through a new fd; no entry is
opened here (the excerpt is `extract`'s) and nothing in the user's folder is changed.
"""

import argparse
import contextlib
import fcntl
import functools
import json
import os
import stat
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field

from tidyfold import (
    backend,
    classify,
    cli,
    datafs,
    extract,
    folders,
    ledger,
    names,
    paths,
    protect,
    strictjson,
    taxonomy,
    view,
)
from tidyfold import run as runstate
from tidyfold.run import Run

_ENTRY_CAP = 2000  # entries shown by `entries`
_CHILD_CAP = 200  # names of a folder read for the model
_NO_ANSWERS = 3  # in a row, then the server is checked again
_MAX_UNANSWERED = 10  # in one call, then `plan` stops
_TOO_MANY = "ten entries got no answer from the model; run plan again to continue"
_UNANSWERED = "unanswered.json"
_STOPPED = "the model did not answer three times in a row; run plan again to continue"
_BUSY = "the run is in use by another tidyfold command"
_DAMAGED = "the plan of the run is damaged; it is not used"
_MODEL = {
    "unreachable": "the model server does not answer; start Ollama",
    "no_program": "the program ollama was not found; install Ollama or put it on PATH",
    "not_ollama": "the port of the model server is answered by something else",
    "bad_name": "the model name in the settings is not valid",
    "absent": "the model is not installed; pull it with Ollama",
    "remote": "the model is not local; choose a local model",
    "not_local": "the model is not local; choose a local model",
    "no_decision": "the model cannot make decisions; choose a decision model",
}


class PlanError(view.UserError):
    private_text = "planning is not possible"


@dataclass(frozen=True)
class Row:
    n: int
    level: int
    folder: str
    src: str
    kind: str  # "file" | "dir" | "link"
    dev: int
    ino: int
    size: int
    mtime_ns: int
    dst: str | None  # canonical folder relative to the target; None = no destination yet
    how: str  # "rule" | "model" | "fallback" | "ask" | "manual" | "skip"
    pct: int | None
    sure: bool
    whole: bool
    reason: str
    # set by `review` from the folder as it is now, never stored; a row with one does not move
    problem: str = ""


@dataclass(frozen=True)
class Item:
    src: str
    name: str
    kind: str
    st: os.stat_result
    verdict: protect.Verdict
    whole: bool  # moved as one piece, never opened


@dataclass
class Entries:
    items: list[Item] = field(default_factory=list)
    skipped: Counter = field(default_factory=Counter)  # reason -> entries left out
    not_entered: list[str] = field(default_factory=list)  # category folders of the level
    left: dict[str, str] = field(default_factory=dict)  # src -> why it is not an entry
    opened: dict[str, tuple[int, int]] = field(default_factory=dict)  # entered by an `open` answer
    walked: set[str] = field(default_factory=set)  # every folder that was listed


@contextlib.contextmanager
def hold(run: Run) -> Iterator[None]:
    """One command at a time works on the run's plan: an exclusive lock, never waited for."""
    try:
        fd = datafs.open_fd(run.root, run.rel / "private" / "hold.lock", create=True)
    except (OSError, ValueError) as e:
        raise PlanError("the run cannot be locked") from e
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            raise PlanError(_BUSY) from e
        yield
    finally:
        os.close(fd)


# rows

_TYPES = {
    "n": (int,),
    "level": (int,),
    "folder": (str,),
    "src": (str,),
    "kind": (str,),
    "dev": (int,),
    "ino": (int,),
    "size": (int,),
    "mtime_ns": (int,),
    "dst": (str, type(None)),
    "how": (str,),
    "pct": (int, type(None)),
    "sure": (bool,),
    "whole": (bool,),
    "reason": (str,),
}
_HOWS = ("rule", "model", "fallback", "ask", "manual", "skip")
_EXTRA = {"list", "time"}  # kept with a row: the hash of its level's list, when it was written

Key = tuple[str, int, int]


def _relative(path: str) -> bool:
    return "\0" not in path and all(part not in ("", ".", "..") for part in path.split("/"))


def _parse(record: dict) -> tuple[Row, str]:
    values = {k: v for k, v in record.items() if k not in _EXTRA}
    if (
        record.keys() != _TYPES.keys() | _EXTRA
        or any(type(values[k]) not in types for k, types in _TYPES.items())
        or type(record["list"]) is not str
        or values["n"] < 1
        or values["kind"] not in ("file", "dir", "link")
        or values["how"] not in _HOWS
        or not _relative(values["src"])
        or (values["dst"] is not None and not _relative(values["dst"]))
    ):
        raise runstate.RunError(_DAMAGED)
    return Row(**values), record["list"]


def _latest(records: Sequence[dict]) -> dict[Key, tuple[Row, str]]:
    """The last row of every (src, dev, ino)."""
    latest: dict[Key, tuple[Row, str]] = {}
    seen: set[int] = set()
    for record in records:
        row, listed = _parse(record)
        if row.n in seen:
            raise runstate.RunError(_DAMAGED)
        seen.add(row.n)
        latest[row.src, row.dev, row.ino] = row, listed
    return latest


def _by_number(found: tuple[Row, str]) -> int:
    return found[0].n


def rows(run: Run) -> list[Row]:
    """The latest row of every entry, in the order of their numbers."""
    return sorted((row for row, _ in _latest(run.read_rows()).values()), key=lambda r: r.n)


def _highest_set_aside(run: Run) -> int:
    """The highest number in rows that were set aside: no number is used twice in a run."""
    high = 0
    for path in (run.root / run.rel / "private").glob("rows.jsonl.stale.*"):
        try:
            seen = ledger.read(run.root, run.rel / "private" / path.name)
        except (ledger.LedgerError, ValueError, OSError):
            continue
        if seen is not None:
            high = max([high, *(r["n"] for r in seen.entries if type(r.get("n")) is int)])
    return high


def state(row: Row, journal: Sequence[dict]) -> str:
    """ "open", "moved" or "undone", by the last finished move or undo of this entry."""
    now = "open"
    for line in journal:
        if (
            line.get("state") == "done"
            and line.get("op") in ("move", "undo_move")
            and (line.get("src"), line.get("dev"), line.get("ino")) == (row.src, row.dev, row.ino)
        ):
            now = "moved" if line["op"] == "move" else "undone"
    return now


def _kind(mode: int) -> str:
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISDIR(mode):
        return "dir"
    if stat.S_ISLNK(mode):
        return "link"
    return "other"


def same_identity(row: Row, st: os.stat_result) -> bool:
    """Is `st` still the entry the row was made for? A folder may change inside."""
    if (row.dev, row.ino, row.kind) != (st.st_dev, st.st_ino, _kind(st.st_mode)):
        return False
    return row.kind == "dir" or (row.size, row.mtime_ns) == (st.st_size, st.st_mtime_ns)


# the population


def _names(fd: int) -> list[str]:
    """The names in the open folder, through a new fd: an older one may give old names."""
    fresh = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
    try:
        return os.listdir(fresh)
    finally:
        os.close(fresh)


def moved_by_us(journal: Sequence[dict]) -> dict[tuple[int, int], int | None]:
    """(dev, ino) of every entry that tidyfold moved or moved back, with the ctime that its last
    such rename left (None if the line does not say)."""
    return {
        (line.get("dev"), line.get("ino")): line.get("ctime_ns")
        for line in journal
        if line.get("state") == "done" and line.get("op") in ("move", "undo_move")
    }


def young_seconds_for(
    st: os.stat_result, young_seconds: int, moved: Mapping[tuple[int, int], int | None]
) -> int:
    """The `young_seconds` to judge this entry with; `moved` is `moved_by_us` of the journal.

    Our own rename sets ctime, so where the ctime is still the one that rename left, only mtime
    counts: 0 once that is old enough. Any later change (content, mode, attribute, another
    rename, a new file with a used inode) gives another ctime.
    """
    ours = moved.get((st.st_dev, st.st_ino)) == st.st_ctime_ns
    return 0 if ours and time.time() - st.st_mtime >= young_seconds else young_seconds


def _moved_whole(journal: Sequence[dict]) -> set[tuple[int, int]]:
    """(dev, ino) of the folders that tidyfold moved as a whole and did not move back."""
    last: dict[tuple, bool] = {}
    for line in journal:
        if line.get("state") == "done" and line.get("op") in ("move", "undo_move"):
            moved = line["op"] == "move" and line.get("whole") is True
            last[line.get("dev"), line.get("ino")] = moved
    return {key for key, moved in last.items() if moved}


def _judge(
    run: Run, root_dev: int, fd: int, name: str, st: os.stat_result, category: bool, young: int
) -> protect.Verdict:
    return protect.protection(
        fd,
        name,
        st,
        root_dev=root_dev,
        extra=run.effective.values["protect_extra"],
        young_seconds=young,
        now=time.time(),
        category=category,
    )


def destination_protected(run: Run, root_fd: int, dst: str) -> bool:
    """A folder that exists on the way to `dst` is protected: nothing may be moved into it."""
    root_dev = os.fstat(root_fd).st_dev

    def check(fd: int, name: str, st: os.stat_result) -> None:
        if (
            stat.S_ISDIR(st.st_mode)
            and _judge(run, root_dev, fd, name, st, True, 0).klass != protect.Klass.FREE
        ):
            raise folders.FolderRefused

    try:
        os.close(folders.dir_chain(root_fd, dst, check))
    except folders.FolderRefused:
        return True
    except OSError:  # not there yet, or no folder: `collision` says what that means
        return False
    return False


def entries(run: Run, root_fd: int, folder: str) -> Entries:
    """What may be sorted at the level of `folder` ("" = the target folder).

    A level folder that does not exist has no entries. One that is not a plain, unprotected folder
    raises `folders.FolderRefused` or `OSError`.
    """
    values = run.effective.values
    root_dev = os.fstat(root_fd).st_dev
    answers = runstate.entry_answers(run)
    journal = run.read_journal()
    whole = _moved_whole(journal)
    ours = moved_by_us(journal)
    if folder:
        subs = {names.key(k): v for k, v in runstate.subcategories(run).items()}
        level = subs.get(names.key(folder), ())
    else:
        level = taxonomy.load(run.root, run.effective)
    catch_all = taxonomy.catch_all(folder).rsplit("/", 1)[-1]
    categories = {names.key(c.name) for c in level} | {names.key(catch_all)}
    out = Entries()

    judge = functools.partial(_judge, run, root_dev)

    def plain(fd: int, name: str, st: os.stat_result) -> None:
        if judge(fd, name, st, True, 0).klass != protect.Klass.FREE:
            raise folders.FolderRefused

    def leave(src: str, reason: str) -> None:
        out.skipped[reason] += 1
        out.left[src] = reason

    def walk(fd: int, prefix: str, excluded: set[str]) -> None:
        out.walked.add(prefix)
        for name in sorted(_names(fd)):
            src = f"{prefix}/{name}" if prefix else name
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                out.skipped["vanished"] += 1
                continue
            is_dir = stat.S_ISDIR(st.st_mode)
            category = is_dir and names.key(name) in excluded
            answer = answers.get((src, st.st_dev, st.st_ino))
            opened = answer is not None and answer.action == "open"
            # an opened folder is a way down, as a category folder is: its age does not count
            young = 0
            if not (opened and is_dir):
                young = young_seconds_for(st, values["young_seconds"], ours)
            verdict = judge(fd, name, st, category, young)
            if verdict.klass in (protect.Klass.NEVER, protect.Klass.SKIP):
                leave(src, verdict.reason)
                continue
            moved = is_dir and (st.st_dev, st.st_ino) in whole
            # a category folder is that, whatever was answered before it became one
            open_it = opened and is_dir and not category and not moved
            if open_it and verdict.klass == protect.Klass.FREE:
                try:
                    below = folders.dir_chain(root_fd, src)
                except FileNotFoundError:
                    out.skipped["vanished"] += 1
                    continue
                except (folders.FolderRefused, OSError):
                    leave(src, "unreadable")
                    continue
                try:
                    out.opened[src] = (st.st_dev, st.st_ino)
                    walk(below, src, set())
                finally:
                    os.close(below)
                continue
            if category:
                leave(src, "category_folder")
                out.not_entered.append(src)
                continue
            unit = verdict.klass in (protect.Klass.UNIT, protect.Klass.SYMLINK)
            out.items.append(Item(src, name, _kind(st.st_mode), st, verdict, unit or moved))

    try:
        top = folders.dir_chain(root_fd, folder, plain)
    except FileNotFoundError:
        return out
    try:
        walk(top, folder, categories)
    finally:
        os.close(top)
    return out


# planning


def _present(root_fd: int, item: Item) -> bool:
    parent = item.src.rpartition("/")[0]
    try:
        fd = folders.dir_chain(root_fd, parent)
        try:
            os.stat(item.name, dir_fd=fd, follow_symlinks=False)
        finally:
            os.close(fd)
    except (folders.FolderRefused, OSError):
        return False
    return True


def _excerpt(root_fd: int, item: Item, chars: int) -> str | None:
    try:
        fd = folders.dir_chain(root_fd, item.src.rpartition("/")[0])
    except (folders.FolderRefused, OSError):
        return None
    try:
        return extract.snippet(fd, item.name, chars)
    finally:
        os.close(fd)


def _children(root_fd: int, src: str) -> list[str]:
    """Up to `_CHILD_CAP` names one level below, hidden ones left out."""
    fd = folders.dir_chain(root_fd, src)
    try:
        found: list[str] = []
        with os.scandir(fd) as listing:
            for entry in listing:
                if not entry.name.startswith("."):
                    found.append(entry.name)
                    if len(found) == _CHILD_CAP:
                        break
        return found
    finally:
        os.close(fd)


def _destination(
    run: Run,
    root_fd: int,
    folder: str,
    level: Sequence[taxonomy.Category],
    item: Item,
    ask: classify.Ask,
) -> dict:
    """The fields of a row that say where the entry goes."""
    values = run.effective.values
    ask_user = {"dst": None, "how": "ask", "pct": None, "sure": False, "whole": False}
    is_dir = item.kind == "dir"
    children: list[str] = []
    if is_dir and not item.whole:
        children = _children(root_fd, item.src)
        threshold = values["threshold_clarity"]
        if not classify.clarity(item.name, children, threshold=threshold, ask=ask):
            return {**ask_user, "reason": "unclear_folder"}

    decision = classify.decide(
        item.name,
        is_dir,
        level,
        threshold=values["threshold_sublevel" if folder else "threshold_level1"],
        ask=ask,
        # a protected entry is judged by its name only: nothing of it goes to the model
        excerpt=lambda: (
            _excerpt(root_fd, item, values["excerpt_chars"])
            if item.verdict.klass == protect.Klass.FREE
            else None
        ),
        children=children,
    )
    if decision.dst_label is None:
        dst = taxonomy.catch_all(folder)
    else:
        name = taxonomy.options(level)[decision.dst_label].name
        dst = f"{folder}/{name}" if folder else name
    return {
        "dst": dst,
        "how": decision.how,
        "pct": decision.pct,
        "sure": decision.sure,
        "whole": item.whole or is_dir,
        "reason": decision.reason,
    }


def _levels(run: Run) -> list[tuple[str, tuple[taxonomy.Category, ...]]]:
    """(folder, its list): the target, then every folder with subcategories, parents first."""
    base = taxonomy.load(run.root, run.effective)
    subs = runstate.subcategories(run)
    by_key = {names.key(k): v for k, v in subs.items()}
    found = [f for k in subs if (f := taxonomy.valid_target(k, base, subs)) is not None]
    found.sort(key=lambda f: (f.count("/"), names.key(f)))
    return [("", base), *((f, by_key[names.key(f)]) for f in found)]


def _failed_tries(run: Run) -> dict[Key, int]:
    """How often the model gave no answer for an entry; only an order, so damage is nothing."""
    try:
        got = datafs.read(run.root, run.rel / "private" / _UNANSWERED)
        found = [] if got is None else strictjson.loads(got[0])
        return {(src, dev, ino): int(count) for src, dev, ino, count in found}
    except (OSError, ValueError, TypeError):
        return {}


def _keep_failed_tries(run: Run, failed: dict[Key, int]) -> None:
    data = json.dumps([[*key, count] for key, count in failed.items()]).encode("ascii")
    try:
        datafs.atomic_write(run.root, run.rel / "private" / _UNANSWERED, data)
    except (OSError, ValueError) as e:
        raise PlanError("cannot write the plan") from e


def plan_run(
    run: Run,
    ask: classify.Ask,
    *,
    limit: int | None = None,
    alive: Callable[[], bool] = lambda: False,
) -> dict:
    """Give every entry without a current row one; returns the counts. The caller holds the run.

    `limit`: stop after this many entries that asked the model. `alive`: is the model server fine.
    """
    started = time.monotonic()
    levels = _levels(run)
    book = run.open_rows()
    latest = _latest(book.entries)
    # of the rows of one path only the newest is current, as for `review.effective_rows`
    newest = {row.src: (row, listed) for row, listed in sorted(latest.values(), key=_by_number)}
    number = max([_highest_set_aside(run), *(row.n for row, _ in latest.values())])
    answers = runstate.entry_answers(run)
    calls, model_seconds = 0, 0.0

    def counted(*args, **kwargs):
        nonlocal calls, model_seconds
        calls += 1
        before = time.monotonic()
        try:
            return ask(*args, **kwargs)
        finally:
            model_seconds += time.monotonic() - before

    skipped: Counter = Counter()
    by_how: Counter = Counter()
    by_reason: Counter = Counter()
    planned = already = unanswered = tried = asked = streak = 0
    stopped = None
    failed = _failed_tries(run)
    present: set[Key] = set()  # the population: what an answer can still be about
    root_fd = folders.open_root(run.target, run.key)
    try:
        todo = []
        claimed: set[Key] = set()  # an opened category folder is also a level of its own
        for folder, level in levels:
            try:
                found = entries(run, root_fd, folder)
            except (folders.FolderRefused, OSError):
                if not folder:
                    raise
                skipped["folder_refused"] += 1
                continue
            skipped.update(found.skipped)
            present |= {(src, *key) for src, key in found.opened.items()}
            listed = taxonomy.base_hash(level)
            for item in found.items:
                key = (item.src, item.st.st_dev, item.st.st_ino)
                if key in claimed:
                    continue
                claimed.add(key)
                old = newest.get(item.src)
                if old is not None and old[1] == listed and same_identity(old[0], item.st):
                    already += 1
                else:
                    todo.append((folder, level, listed, item, key))

        todo.sort(key=lambda t: failed.get(t[4], 0))  # stable: else parents first
        for folder, level, listed, item, key in todo:
            if stopped or (limit is not None and asked == limit):
                break
            tried += 1
            if not _present(root_fd, item):
                skipped["vanished"] += 1
                continue
            before = calls
            answer = answers.get(key)
            if answer is not None and answer.action != "open":
                where = {"dst": None, "how": "ask", "pct": None, "sure": False}
                where |= {"whole": item.whole, "reason": "answered"}
            else:
                try:
                    where = _destination(run, root_fd, folder, level, item, counted)
                except classify.NoAnswer:
                    unanswered += 1
                    streak += 1
                    failed[key] = failed.get(key, 0) + 1
                    if unanswered == _MAX_UNANSWERED:
                        stopped = _TOO_MANY
                    elif streak == _NO_ANSWERS:
                        if alive():
                            streak = 0
                        else:
                            stopped = _STOPPED
                    continue
                except FileNotFoundError:
                    skipped["vanished"] += 1
                    continue
                except (folders.FolderRefused, OSError):
                    skipped["unreadable"] += 1
                    continue
            if calls != before:
                asked += 1
                streak = 0
            failed.pop(key, None)
            number += 1
            row = Row(
                n=number,
                level=folder.count("/") + 2 if folder else 1,
                folder=folder,
                src=item.src,
                kind=item.kind,
                dev=item.st.st_dev,
                ino=item.st.st_ino,
                size=item.st.st_size,
                mtime_ns=item.st.st_mtime_ns,
                **where,
            )
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            stored = asdict(row)
            del stored["problem"]
            try:
                book.append({**stored, "list": listed, "time": stamp})
            except (ledger.LedgerError, ValueError, OSError) as e:
                raise PlanError("cannot write the plan") from e
            planned += 1
            by_how[row.how] += 1
            if row.reason:
                by_reason[row.reason] += 1
    finally:
        os.close(root_fd)
    _keep_failed_tries(run, failed)
    journal = run.read_journal()
    moved = {
        (row.src, row.dev, row.ino) for row, _ in latest.values() if state(row, journal) == "moved"
    }
    return {
        "run": run.id,
        "planned": planned,
        "already_planned": already,
        "by_how": dict(by_how),
        "by_reason": dict(by_reason),
        "skipped": dict(skipped),
        "unanswered": unanswered,
        "left": len(todo) - tried,
        "rows_set_aside": book.quarantined is not None,
        "stopped": stopped,
        "answers_unmatched": len(set(answers) - claimed - present - moved),
        "model_calls": calls,
        "seconds": round(time.monotonic() - started, 1),
        "seconds_per_call": round(model_seconds / calls, 2) if calls else None,
    }


# commands


def _load(args: argparse.Namespace) -> Run:
    try:
        root = cli.data_dir()
    except paths.UnsafeDataRoot as e:
        raise PlanError("data directory unusable") from e
    run = runstate.load(root, args.run)
    runstate.use_view(args, run)
    return run


def _plan(args: argparse.Namespace) -> int:
    run = _load(args)
    taxonomy.load(run.root, run.effective)
    with hold(run):
        spec = backend.spec_from(run.effective)
        model = backend.verify(spec)
        if not isinstance(model, backend.Verified):
            raise PlanError(_MODEL.get(model[0], "the model is not usable"))
        payload = plan_run(
            run,
            functools.partial(backend.ask, model),
            limit=args.limit,
            alive=lambda: isinstance(backend.verify(spec), backend.Verified),
        )
    cli.emit(payload)
    return 4 if payload["stopped"] else 0


def _entries(args: argparse.Namespace) -> int:
    run = _load(args)
    folder = args.folder
    if folder:
        base = taxonomy.load(run.root, run.effective)
        folder = taxonomy.valid_target(folder, base, runstate.subcategories(run))
        if folder is None:
            raise PlanError("this is not a folder of the category lists")
    root_fd = folders.open_root(run.target, run.key)
    try:
        found = entries(run, root_fd, folder)
    finally:
        os.close(root_fd)
    shown = [
        {"name": args.view.for_claude(i.src), "kind": i.kind, "whole": i.whole}
        for i in found.items[:_ENTRY_CAP]
    ]
    cli.emit({"entries": shown, "total": len(found.items), "skipped": dict(found.skipped)})
    return 0


def _positive(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def _sample(*last: str):
    return lambda d: [
        ["categories", "--init", "de"],
        ["start", str(d), "--set", "young_seconds=0", "threshold_level1=95"],
        list(last),
    ]


def register(reg) -> None:
    p = reg.add(
        "plan",
        mutating=False,
        help="decide where every entry of a run should go (moves nothing)",
        sample=_sample("plan", "{run}"),
        shows_names=True,
    )
    p.add_argument("run")
    p.add_argument("--limit", type=_positive, help="stop after this many model decisions")
    p.set_defaults(func=_plan)
    p = reg.add(
        "entries",
        mutating=False,
        help="list what may be sorted in one folder of a run",
        sample=_sample("entries", "{run}", "--folder", ""),
        shows_names=True,
    )
    p.add_argument("run")
    p.add_argument("--folder", required=True, help='relative to the target; "" is the target')
    p.set_defaults(func=_entries)
