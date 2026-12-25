"""The report of a run (A19): where it stands, derived from the records on every call.

Nothing is counted twice or kept: rows and answers come from `review.effective_rows`, the problem
of an open row from `review.check`, what was done from the journal, what is left alone from
`plan.entries`. It works at every point of a run. A part that cannot be known (rows set aside,
target gone) is null and named, never zero; a damaged journal stops the command, because every
number of moved entries would be a guess.

An entry is one object (device and inode). Its standing moves are chained, so it has one count and
one current place however many levels it went down, and of its rows only the current one counts.

The state says only what the journal and the existence of rows say, the same way for one run
and for the list; it never says that nothing is left. That is the folder's to say: `still_there`
is what `plan.entries` offers on this call and the user has not skipped, whether it was planned or
not. `waiting` says what `move` would take now. A moved entry that is no longer at its place is
`moved_missing`, not `moved`.

Without RUN the runs are listed, to find an earlier one.

Every row with a problem is in exactly one group: `collisions`, `stale`, `gone`, `folder_closed`,
and `left_out` for every other code, so a new code cannot drop out of the report.

The output names at most 20 entries per group, through the run's view. The full list with real
names goes to `private/report.json`; nothing else is written.
"""

import argparse
import json
import os
import time
from collections import Counter
from collections.abc import Sequence
from dataclasses import replace
from pathlib import PurePosixPath

from tidyfold import (
    approve,
    cli,
    config,
    datafs,
    folders,
    icloud,
    journal,
    ledger,
    levels,
    names,
    paths,
    plan,
    review,
    scan,
    strictjson,
    taxonomy,
    view,
)
from tidyfold import run as runs

_EXAMPLES = 20
_RUNS = 50  # the newest runs that the list names
_FILE = "report.json"
_PROBLEM_GROUPS = {
    "stale": "stale",
    "gone": "gone",
    "folder_closed": "folder_closed",
    **dict.fromkeys(
        (
            "blocked",
            "exists",
            "same_target",
            "into_itself",
            "already_there",
            "destination_protected",
        ),
        "collisions",
    ),
}
_OTHER_PROBLEM = "left_out"
_SORTED = "category_folder"


class ReportError(view.UserError):
    private_text = "the report cannot be made"


def _settings(bare: runs.Bare) -> runs.Run | None:
    """The run with its settings, without the check of the target; None if they are not usable."""
    try:
        got = datafs.read(bare.root, bare.rel / "private" / "overrides.json")
        overrides = None if got is None else strictjson.loads(got[0])
        if not isinstance(overrides, dict):
            return None
        effective = config.load(bare.root, overrides)
    except (view.UserError, OSError, ValueError):
        return None
    return runs.Run(
        bare.root, bare.id, bare.rel, bare.target, bare.key, bare.private, effective=effective
    )


def _load(root, run_id: str) -> tuple[runs.Bare, runs.Run | None, str]:
    """(bare run, run with settings or None if they are unusable, state of the target)."""
    bare = runs.load_for_undo(root, run_id)
    try:
        return bare, runs.load(root, run_id), "ok"
    except view.UserError:
        pass
    try:
        st = os.stat(bare.target)
    except OSError:
        target = "gone"
    else:
        target = "ok" if (st.st_dev, st.st_ino) == bare.key else "replaced"
    run = _settings(bare)
    if run is not None and target == "ok":
        target = "refused"  # the settings are sound, so it was the folder
    return bare, run, target


def _list_loads(run: runs.Run) -> bool:
    """The category list is a setting too: without it the folder cannot be looked through."""
    try:
        taxonomy.load(run.root, run.effective)
    except taxonomy.TaxonomyError:
        return False
    return True


def _stale_or_damaged(run: runs.Run) -> str:
    """Why `read_rows` refuses: a sound file of other settings or another version is set aside."""
    try:
        ledger.read(run.root, run.rel / "private" / "rows.jsonl")
    except (ledger.LedgerError, ValueError, OSError):
        return "unreadable"
    return "set_aside"


def _rows(run: runs.Run | None) -> tuple[str, list[plan.Row] | None, str | None]:
    """(status of the plan, the newest row per path with its answer, time of the last row).

    With the target gone or replaced the rows are unjudged (`review.folder_there`); they are None
    if they cannot be read.
    """
    if run is None:
        return "unreadable", None, None
    try:
        records = run.read_rows()
    except view.UserError:
        return _stale_or_damaged(run), None, None
    if not records:
        return "none", [], None
    last = max((r["time"] for r in records if type(r.get("time")) is str), default=None)
    try:
        rows = review.effective_rows(run, include_done=True)
    except (view.UserError, OSError):
        return "unreadable", None, last
    newest = {row.src: row for row in rows}  # ordered by n
    return "current", list(newest.values()), last


def _population(run: runs.Run, root_fd: int) -> tuple[dict[str, int], list[str], list[str]]:
    """(entries left alone per reason, unsorted entries that are cloud placeholders, unsorted
    entries the user has not skipped).

    A folder that cannot be looked into counts as an entry itself: nothing says it is empty.
    """
    answers = runs.entry_answers(run)
    opened = {src for (src, _, _), answer in answers.items() if answer.action == "open"}
    skipped: Counter = Counter()
    cloud = []
    still: set[str] = set()
    for folder in ["", *(f for f, has_subs in levels.folders_of(run) if has_subs)]:
        try:
            found = plan.entries(run, root_fd, folder)
        except (folders.FolderRefused, OSError):
            if not folder:
                raise
            skipped["folder_refused"] += 1
            still.add(folder)
            continue
        skipped.update(found.skipped)
        cloud += [i.src for i in found.items if icloud.of_stat(i.st).cloud]
        for item in found.items:
            answer = answers.get((item.src, item.st.st_dev, item.st.st_ino))
            if answer is None or answer.action != "skip":
                still.add(item.src)
        # opened, not walked, for whatever reason: nothing says its content is sorted
        still |= {src for src, why in found.left.items() if why != _SORTED and src in opened}
    skipped.pop(_SORTED, None)  # the sorted folders themselves
    return dict(skipped), cloud, sorted(still)


Entry = tuple[int, int, str]  # (dev, ino, path it had before its first move)


def _chains(lines: Sequence[dict]) -> tuple[dict[Entry, Entry], list[tuple[Entry, str]]]:
    """Moves chained per object: (where one led -> the entry, (entry, current place) of each).

    A move goes on from the one that brought the same object to its source. Two names of one
    file (hard links) are two entries: their paths differ.
    """
    origin: dict[Entry, Entry] = {}
    at: dict[Entry, Entry] = {}
    for line in lines:
        here = line["dev"], line["ino"], line["src"]
        there = line["dev"], line["ino"], line["dst"]
        entry = origin.get(here, here)
        at.pop(here, None)
        origin[there] = at[there] = entry
    return origin, [(entry, place[2]) for place, entry in at.items()]


def _look(root_fd: int, path: str) -> os.stat_result | None:
    try:
        return journal.lookup(root_fd, path)
    except (folders.FolderRefused, OSError):
        return None


def _holds(root_fd: int, entry: Entry, place: str) -> bool:
    st = _look(root_fd, place)
    return st is not None and (st.st_dev, st.st_ino) == entry[:2]


def _places(root_fd: int, chains: list, back: list[Entry]) -> tuple[list, list, set, list[str]]:
    """(chains that hold, chains that lack their entry, entries taken back that are where they
    came from, places of the holding ones that are only in iCloud).

    A chain that lacks its object is dropped, not missing, if a later chain of the same object
    holds it, or an entry taken back holds it again: then the user renamed it between two moves
    and it is counted once, there. Hard links have a chain each and both hold.
    """
    seen = []
    for entry, place in chains:
        st = _look(root_fd, place)
        holds = st is not None and (st.st_dev, st.st_ino) == entry[:2]
        seen.append((entry, place, holds, holds and icloud.of_stat(st).cloud))
    taken_back = [entry for entry in back if _holds(root_fd, entry, entry[2])]
    kept, missing = [], []
    for i, (entry, place, holds, _) in enumerate(seen):
        if holds:
            kept.append((entry, place))
            continue
        elsewhere = [e for e, _, h, _ in seen[i + 1 :] if h] + taken_back
        if entry[:2] not in {e[:2] for e in elsewhere}:
            missing.append((entry, place))
    return kept, missing, set(taken_back), [place for _, place, _, cloud in seen if cloud]


def _opened_away(row: plan.Row, answers: dict, sources: set[str]) -> bool:
    """A folder the user opened is no entry any more once its contents have rows."""
    answer = answers.get((row.src, row.dev, row.ino))
    if answer is None or answer.action != "open":
        return False
    return any(other.startswith(f"{row.src}/") for other in sources)


def _current(rows: list[plan.Row], origin: dict[Entry, Entry]) -> dict[Entry, plan.Row]:
    """One row per entry, the newest one; `review` has left out a `gone` one beside another."""
    out: dict[Entry, plan.Row] = {}
    for row in sorted(rows, key=lambda r: r.n):
        here = row.dev, row.ino, row.src
        out[origin.get(here, here)] = row
    return out


def _on_disk(run: runs.Run, chains: list, back: list[Entry]) -> dict:
    """What only the target folder can say, without a row: what is still to sort, what is left
    alone, where the moved entries are."""
    root_fd = folders.open_root(run.target, run.key)
    try:
        skipped, cloud, still = _population(run, root_fd)
        chains, missing, there, moved_cloud = _places(root_fd, chains, back)
    finally:
        os.close(root_fd)
    return {
        "chains": chains,
        "missing": missing,
        "there": there,
        "cloud": sorted({*cloud, *moved_cloud}),
        "skipped": skipped,
        "still": still,
    }


def _of_the_rows(run: runs.Run) -> tuple[dict[int, str], int]:
    """(problem of every open row, how many of them `move` would take now)."""
    checked = review.check(run)
    return {row.n: row.problem for row in checked}, sum(approve.ready(run, row) for row in checked)


def _started(run_id: str) -> str:
    """A run id begins with its UTC time."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.strptime(run_id[:15], "%Y%m%d-%H%M%S"))


def _last(done: Sequence[dict], op: str) -> str | None:
    return max((e["time"] for e in done if e["op"] == op), default=None)


def _planned(bare: runs.Bare) -> bool:
    """There are rows, set aside or not; rows that cannot be read are rows."""
    private = bare.rel / "private"
    try:
        found = ledger.read(bare.root, private / "rows.jsonl")
    except (view.UserError, ledger.LedgerError, OSError, ValueError):
        return True
    if found is None:
        return any((bare.root / private).glob("rows.jsonl.stale.*"))
    return bool(found.entries)


def _state(planned: bool, unfinished: list, done: list, standing: list) -> str:
    """Where the run stands by its journal; it says nothing about what is left."""
    if unfinished:
        return "interrupted"
    changes = [e["op"] for e in done if e["op"] != "ds_store"]
    if standing and changes[-1].startswith("undo_"):
        return "partly_undone"  # an undo stopped, or left what it could not take back
    if any(e["op"] == "move" for e in standing):
        return "entries_moved"
    if any(e["op"] == "move" for e in done):
        return "undone"
    return "planned" if planned else "new"


def _journal(bare: runs.Bare) -> tuple[list, list, list]:
    """(all lines, done lines, standing changes) of a journal that is sound."""
    entries = bare.read_journal()
    for entry in entries:
        journal.parse(entry)
    return entries, [e for e in entries if e["state"] == "done"], journal.effects(entries)


def _moves(done: list, standing: list) -> tuple[dict, list, list[Entry]]:
    """(origin of every place, standing chains, entries taken back)."""
    origin, ever = _chains([e for e in done if e["op"] == "move"])
    _, chains = _chains([e for e in standing if e["op"] == "move"])
    back = {entry for entry, _ in ever} - {entry for entry, _ in chains}
    return origin, chains, sorted(back, key=lambda entry: entry[2])


def _collect(bare: runs.Bare, run: runs.Run | None, target: str) -> tuple[dict, dict, dict]:
    """(plain facts, groups of paths, what only the report file says). Unknown is None."""
    entries, done, standing = _journal(bare)
    origin, chains, back = _moves(done, standing)
    unfinished = journal.pending(entries)

    status, rows, last_plan = _rows(run)
    known = rows is not None
    rows = rows or []
    sources = {r.src for r in rows}
    answers = runs.entry_answers(run) if rows else {}
    folder, problems, waiting = None, None, None
    usable = run is not None and _list_loads(run)
    if target == "ok" and usable:
        try:
            folder = _on_disk(run, chains, back)
        except (view.UserError, OSError):
            target = "unreadable"
    if folder and known:
        try:
            problems, waiting = _of_the_rows(run)
        except (view.UserError, OSError):
            target = "unreadable"
    missing = None
    if folder:
        chains, missing = folder["chains"], folder["missing"]
    if problems is not None:
        rows = [replace(r, problem=problems.get(r.n, r.problem)) for r in rows]
    by_entry = _current(rows, origin)
    # an opened folder that `move` removed once it was empty is not a lost entry
    for line in standing:
        if line["op"] == "rmdir":
            by_entry.pop((line["dev"], line["ino"], line["src"]), None)
    by_entry = {k: r for k, r in by_entry.items() if not _opened_away(r, answers, sources)}
    if folder:  # an entry that `undo` took back is, by the journal, where it came from
        by_entry = {
            k: r for k, r in by_entry.items() if r.problem != "gone" or k not in folder["there"]
        }
    rows = list(by_entry.values())

    # as in `review`: a vanished entry or one of a closed folder has nothing left to decide
    judged = [r for r in rows if r.problem not in ("gone", "folder_closed")]
    asked = [r for r in judged if r.how != "skip"]
    suspicious = {r.src for r in asked if r.reason == "suspicious"}
    seen = [k[2] for k in by_entry] + [e[2] for e, _ in [*chains, *(missing or [])]]
    suspicious.update(s for s in seen if scan.anomalies(s.rsplit("/", 1)[-1]))

    def of_rows(found: list[plan.Row]) -> list[str] | None:
        return [r.src for r in found] if known else None

    groups = {
        "still_there": folder and folder["still"],
        "moved": [entry[2] for entry, _ in chains],
        "moved_missing": None if missing is None else [entry[2] for entry, _ in missing],
        "moved_back": [entry[2] for entry in back],
        "unfinished": [e["src"] or e["dst"] for e in unfinished],
        # an undone entry is offered again, as in `review`
        "open": of_rows(
            [r for r in rows if r.problem != "gone" and plan.state(r, entries) != "moved"]
        ),
        "unsure": of_rows([r for r in judged if not r.sure]),
        "asking": of_rows([r for r in asked if r.how == "ask" or r.dst is None]),
        "skipped_by_user": of_rows([r for r in judged if r.how == "skip"]),
        "suspicious": sorted(suspicious) if known else None,
    }
    for group in (*dict.fromkeys(_PROBLEM_GROUPS.values()), _OTHER_PROBLEM):
        groups[group] = None
        if problems is not None:
            groups[group] = [
                r.src
                for r in rows
                if r.problem and _PROBLEM_GROUPS.get(r.problem, _OTHER_PROBLEM) == group
            ]
    groups["cloud"] = folder and folder["cloud"]
    problem_of = None
    if problems is not None:
        problem_of = {r.src: r.problem for r in rows if r.problem}
    facts = {
        "run": bare.id,
        "state": _state(_planned(bare), unfinished, done, standing),
        "waiting": waiting,
        "target": target,
        "settings": "ok" if usable else "unusable",
        "plan": {
            "status": status,
            "earlier_set_aside": any((bare.root / bare.rel / "private").glob("rows.jsonl.stale.*")),
        },
        "skipped": folder and folder["skipped"],
        "problems": None if problem_of is None else dict(Counter(problem_of.values())),
        "folders": {
            "made": sum(e["op"] == "mkdir" for e in standing),
            "removed": sum(e["op"] == "rmdir" for e in standing),
            "taken_back": sum(e["op"] == "undo_mkdir" for e in done),
            "restored": sum(e["op"] == "undo_rmdir" for e in done),
        },
        "settings_hash": run.effective.hash if run else None,
        "overrides": dict(run.effective.overrides) if run else None,
        "times": {
            "started": _started(bare.id),
            "last_plan": last_plan,
            "last_move": _last(done, "move"),
            "last_undo": _last(done, "undo_move"),
        },
    }
    moved_to = {entry[2]: place for entry, place in chains}
    return facts, groups, {"moved_to": moved_to, "problem_of": problem_of}


def _json_bytes(obj: object) -> bytes:
    """Readable JSON; a character that could mislead in an editor stays an escape."""
    text = json.dumps(obj, ensure_ascii=False, indent=1)
    return "".join(
        c if c == "\n" or names.safe_text(c) else json.dumps(c)[1:-1] for c in text
    ).encode("utf-8")


def _write(bare: runs.Bare, facts: dict, groups: dict, more: dict) -> str:
    """The full list with real names, for the user; returns its path."""
    rel: PurePosixPath = bare.rel / "private" / _FILE
    full = {**facts, "entries": groups, **more}
    try:
        datafs.atomic_write(bare.root, rel, _json_bytes(full))
    except (OSError, ValueError) as e:
        raise ReportError("cannot write the report file") from e
    return str(bare.root / rel)


def _shown(facts: dict, groups: dict, shown: view.View) -> dict:
    out = dict(facts)
    for name, found in groups.items():
        out[name] = None
        if found is not None:
            examples = [shown.for_claude(src) for src in found[:_EXAMPLES]]
            out[name] = {"count": len(found), "examples": examples}
    if shown.private and out["overrides"] is not None:
        out["overrides"] = dict.fromkeys(out["overrides"])  # a pattern can be a name
    return out


def _one_of_the_list(root, run_id: str, shown: view.View) -> dict:
    """What the records of one run say, without a look into its folder."""
    out = {"run": run_id, "state": "unreadable", "folder": None, "moved": None}
    try:
        out["started"] = _started(run_id)
        bare = runs.load_for_undo(root, run_id)
        if not (shown.private or bare.private):  # a private run never shows its path
            out["folder"] = shown.escape(bare.target)
        entries, done, standing = _journal(bare)
        _, chains, _ = _moves(done, standing)
        out["state"] = _state(_planned(bare), journal.pending(entries), done, standing)
        out["moved"] = len(chains)
    except (view.UserError, OSError, ValueError):
        pass  # listed as unreadable
    return out


def _list(root, args: argparse.Namespace) -> int:
    # an id begins with its time: newest first
    names_found = (p.parent.name for p in (root / "runs").glob("*/run.json"))
    found = sorted(filter(runs.is_id, names_found), reverse=True)
    wanted = found if args.all else found[:_RUNS]
    listed = [_one_of_the_list(root, i, args.view) for i in wanted]
    cli.emit({"runs": listed, "total": len(found), "not_shown": len(found) - len(wanted)})
    return 0


def _report(args: argparse.Namespace) -> int:
    try:
        root = cli.data_dir()
    except paths.UnsafeDataRoot as e:
        raise ReportError("data directory unusable") from e
    if args.run is None:
        return _list(root, args)
    bare, run, target = _load(root, args.run)
    runs.use_view(args, bare)
    with plan.hold(bare):
        facts, groups, more = _collect(bare, run, target)
        file = _write(bare, facts, groups, more)
        cli.emit({**_shown(facts, groups, args.view), "file": file})
    return 0


def _sample(folder) -> list[list[str]]:
    mac = os.uname().sysname == "Darwin"  # elsewhere the hash of `review` is needed
    return [
        ["categories", "--init", "de"],
        ["start", str(folder), "--set", "young_seconds=0"],
        ["plan", "{run}"],
        ["report", "{run}"],
        ["report"],
        *([["approve", "{run}"]] if mac else []),
        ["move", str(folder), "--run", "{run}", "--confirm"],
        ["report", "{run}"],
    ]


def register(reg) -> None:
    p = reg.add(
        "report",
        mutating=False,
        help="show what happened in a run and what is left; without RUN list the runs",
        sample=_sample,
        shows_names=True,
    )
    p.add_argument("run", nargs="?")
    p.add_argument("--all", action="store_true", help="list every run, not only the newest")
    p.set_defaults(func=_report)
