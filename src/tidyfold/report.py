"""The report of a run (A19): where it stands, derived from the records on every call.

Nothing is counted twice or kept: rows and answers come from `review.effective_rows`, what was
done from the journal, what is left alone from `plan.entries`. It works at every point of a run.
A part that cannot be known (rows set aside, target gone) is null and named, never zero; a
damaged journal stops the command, because every number of moved entries would be a guess.

The output names at most 20 entries per group, through the run's view. The full list with real
names goes to `private/report.json`; nothing else is written.
"""

import argparse
import os
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import PurePosixPath

from tidyfold import (
    cli,
    config,
    datafs,
    folders,
    icloud,
    journal,
    paths,
    plan,
    review,
    scan,
    view,
)
from tidyfold import run as runs

_EXAMPLES = 20
_FILE = "report.json"


class ReportError(view.UserError):
    private_text = "the report cannot be made"


def _settings(bare: runs.Bare) -> runs.Run | None:
    """The run with its settings, without the check of the target; None if they are not usable."""
    try:
        overrides = runs._read_object(bare.root, bare.rel / "private" / "overrides.json")
        effective = config.load(bare.root, overrides)
    except view.UserError:
        return None
    return runs.Run(
        bare.root, bare.id, bare.rel, bare.target, bare.key, bare.private, effective=effective
    )


def _load(root, run_id: str) -> tuple[runs.Bare, runs.Run | None, str]:
    """(bare run, run with settings or None, state of the target)."""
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
        target = "refused" if (st.st_dev, st.st_ino) == bare.key else "replaced"
    return bare, _settings(bare), target


def _rows(run: runs.Run | None, target: str) -> tuple[str, list[plan.Row] | None, str | None]:
    """(status of the plan, the newest row per path with its answer, time of the last row).

    The rows are None if they cannot be read: `effective_rows` also looks at the target folder.
    """
    if run is None:
        return "unreadable", None, None
    try:
        records = run.read_rows()
    except view.UserError as e:
        return ("set_aside" if str(e) == runs._STALE_ROWS else "unreadable"), None, None
    if not records:
        return "none", [], None
    last = max((r["time"] for r in records if type(r.get("time")) is str), default=None)
    try:
        rows = review.effective_rows(run, include_done=True)
    except (view.UserError, OSError):
        return ("unreadable" if target == "ok" else "current"), None, last
    newest = {row.src: row for row in rows}  # ordered by n
    return "current", list(newest.values()), last


def _population(run: runs.Run, root_fd: int) -> tuple[dict[str, int], list[str]]:
    """(entries left alone per reason, unsorted entries that are cloud placeholders)."""
    skipped: Counter = Counter()
    cloud = []
    for folder, _level in plan._levels(run):
        try:
            found = plan.entries(run, root_fd, folder)
        except (folders.FolderRefused, OSError):
            if not folder:
                raise
            skipped["folder_refused"] += 1
            continue
        skipped.update(found.skipped)
        cloud += [i.src for i in found.items if icloud.of_stat(i.st).cloud]
    skipped.pop("category_folder", None)  # the sorted folders themselves
    return dict(skipped), cloud


def _moved_cloud(root_fd: int, moves: Sequence[dict]) -> list[str]:
    found = []
    for line in moves:
        try:
            st = journal.lookup(root_fd, line["dst"])
        except (folders.FolderRefused, OSError):
            continue
        if st is not None and icloud.of_stat(st).cloud:
            found.append(line["dst"])
    return found


def _on_disk(run: runs.Run, moves: Sequence[dict]) -> dict:
    """What only the target folder can say: collisions, stale rows, skipped, placeholders."""
    checked = review.check(run)
    root_fd = folders.open_root(run.target, run.key)
    try:
        skipped, cloud = _population(run, root_fd)
        cloud += _moved_cloud(root_fd, moves)
    finally:
        os.close(root_fd)
    return {
        "collisions": [row.src for row, problem in checked if problem not in ("", "stale")],
        "stale": [row.src for row, problem in checked if problem == "stale"],
        "cloud": sorted(set(cloud)),
        "skipped": skipped,
    }


def _started(run_id: str) -> str:
    """A run id begins with its UTC time."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.strptime(run_id[:15], "%Y%m%d-%H%M%S"))


def _last(done: Sequence[dict], op: str) -> str | None:
    return max((e["time"] for e in done if e["op"] == op), default=None)


def _state(plan_status: str, unfinished: list, moves: list, back: list, open_movable: bool) -> str:
    if unfinished:
        return "interrupted"
    if moves:
        return "partly_moved" if open_movable else "moved"
    if back:
        return "undone"
    return "new" if plan_status == "none" else "planned"


def _collect(bare: runs.Bare, run: runs.Run | None, target: str) -> tuple[dict, dict]:
    """(plain facts, groups of paths). A group that cannot be known is None."""
    entries = bare.read_journal()
    for entry in entries:
        journal.parse(entry)
    done = [e for e in entries if e["state"] == "done"]
    standing = journal.effects(entries)
    moves = [e for e in standing if e["op"] == "move"]
    still = {(e["src"], e["dev"], e["ino"]) for e in moves}
    back = sorted(
        {(e["src"], e["dev"], e["ino"]) for e in done if e["op"] == "move"} - still,
    )
    unfinished = journal.pending(entries)

    status, rows, last_plan = _rows(run, target)
    known = rows is not None
    rows = rows or []
    # an undone entry is offered again, as in `review`
    open_rows = [r for r in rows if plan.state(r, entries) != "moved"]
    disk = None
    if target == "ok" and run is not None and known:
        try:
            disk = _on_disk(run, moves)
        except (view.UserError, OSError):
            target = "unreadable"

    asked = [r for r in rows if r.how != "skip"]
    suspicious = {r.src for r in asked if r.reason == "suspicious"}
    seen = [r.src for r in rows] + [e["src"] for e in moves]
    suspicious.update(s for s in seen if scan.anomalies(s.rsplit("/", 1)[-1]))

    def of_rows(found: list[plan.Row]) -> list[str] | None:
        return [r.src for r in found] if known else None

    groups = {
        "moved": [e["src"] for e in moves],
        "moved_back": [src for src, _, _ in back],
        "unfinished": [e["src"] or e["dst"] for e in unfinished],
        "open": of_rows(open_rows),
        "unsure": of_rows([r for r in rows if not r.sure]),
        "asking": of_rows([r for r in asked if r.how == "ask" or r.dst is None]),
        "skipped_by_user": of_rows([r for r in rows if r.how == "skip"]),
        "suspicious": sorted(suspicious) if known else None,
        "collisions": disk and disk["collisions"],
        "stale": disk and disk["stale"],
        "cloud": disk and disk["cloud"],
    }
    movable = any(review.movable(r) for r in open_rows)
    facts = {
        "run": bare.id,
        "state": _state(status, unfinished, moves, back, movable),
        "target": target,
        "plan": {
            "status": status,
            "earlier_set_aside": any((bare.root / bare.rel / "private").glob("rows.jsonl.stale.*")),
        },
        "skipped": disk and disk["skipped"],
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
    return facts, groups


def _write(bare: runs.Bare, facts: dict, groups: dict) -> str:
    """The full list with real names, for the user; returns its path."""
    rel: PurePosixPath = bare.rel / "private" / _FILE
    moved_to = {
        e["src"]: e["dst"] for e in journal.effects(bare.read_journal()) if e["op"] == "move"
    }
    try:
        datafs.atomic_write(
            bare.root,
            rel,
            review._json_bytes({**facts, "entries": groups, "moved_to": moved_to}),
        )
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


def _report(args: argparse.Namespace) -> int:
    try:
        root = cli.data_dir()
    except paths.UnsafeDataRoot as e:
        raise ReportError("data directory unusable") from e
    bare, run, target = _load(root, args.run)
    runs.use_view(args, bare)
    with plan.hold(bare):
        facts, groups = _collect(bare, run, target)
        file = _write(bare, facts, groups)
        cli.emit({**_shown(facts, groups, args.view), "file": file})
    return 0


def _sample(folder) -> list[list[str]]:
    mac = os.uname().sysname == "Darwin"  # elsewhere the hash of `review` is needed
    return [
        ["categories", "--init", "de"],
        ["start", str(folder), "--set", "young_seconds=0"],
        ["plan", "{run}"],
        ["report", "{run}"],
        *([["approve", "{run}"]] if mac else []),
        ["move", str(folder), "--run", "{run}", "--confirm"],
        ["report", "{run}"],
    ]


def register(reg) -> None:
    p = reg.add(
        "report",
        mutating=False,
        help="show what happened in a run and what is left",
        sample=_sample,
        shows_names=True,
    )
    p.add_argument("run")
    p.set_defaults(func=_report)
