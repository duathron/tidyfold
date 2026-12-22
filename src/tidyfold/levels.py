"""Which folders are full enough for another level (A17): counted, never judged.

The folders are those the lists name: the category folders of the target and, below each, the
folders of its approved subcategories. Catch-all folders take no subcategories and are left out.
The number of a folder is what `plan.entries` offers there; there is no second population. It is
asked with `young_seconds` 0, because this command follows a move, and every entry just moved
would otherwise count as too young. A folder is listed when it holds more than `fill_threshold`
entries; one that does not exist holds none; one that may not be entered or read is named with a
fixed reason.

Folder names here are names of the lists, as in `review`: they go back into `--folder`, so no
placeholder replaces them. No entry name is printed.
"""

import argparse
import os
from collections.abc import Iterator
from dataclasses import replace
from types import MappingProxyType

from tidyfold import cli, folders, names, paths, plan, taxonomy, view
from tidyfold import run as runs


class LevelsError(view.UserError):
    private_text = "the folders cannot be counted"


def _listed(run: runs.Run) -> Iterator[tuple[str, bool]]:
    """(folder, has subcategories): every folder the lists name, parents before children."""
    subs = {names.key(k): v for k, v in runs.subcategories(run).items()}
    todo = [("", cat) for cat in taxonomy.load(run.root, run.effective)]
    while todo:
        parent, cat = todo.pop(0)
        folder = f"{parent}/{cat.name}" if parent else cat.name
        below = subs.get(names.key(folder), ())
        yield folder, bool(below)
        todo += [(folder, sub) for sub in below]


def _count(run: runs.Run, root_fd: int, folder: str) -> int:
    values = MappingProxyType({**run.effective.values, "young_seconds": 0})
    aged = replace(run, effective=replace(run.effective, values=values))
    return len(plan.entries(aged, root_fd, folder).items)


def survey(run: runs.Run) -> dict:
    values = run.effective.values
    full, refused = [], []
    root_fd = folders.open_root(run.target, run.key)
    try:
        for folder, has_subs in _listed(run):
            try:
                count = _count(run, root_fd, folder)
            except folders.FolderRefused:
                refused.append({"folder": folder, "reason": "refused"})
                continue
            except NotADirectoryError:
                refused.append({"folder": folder, "reason": "not_a_folder"})
                continue
            except OSError:
                refused.append({"folder": folder, "reason": "unreadable"})
                continue
            if count > values["fill_threshold"]:
                full.append(
                    {
                        "folder": folder,
                        "entries": count,
                        "subcategories": has_subs,
                        # the rule of `answer --folder`
                        "further_level": len(folder.split("/")) < values["max_depth"],
                    }
                )
    finally:
        os.close(root_fd)
    return {
        "run": run.id,
        "fill_threshold": values["fill_threshold"],
        "max_depth": values["max_depth"],
        "folders": full,
        "not_counted": refused,
    }


def _levels(args: argparse.Namespace) -> int:
    try:
        root = cli.data_dir()
    except paths.UnsafeDataRoot as e:
        raise LevelsError("data directory unusable") from e
    run = runs.load(root, args.run)
    runs.use_view(args, run)
    cli.emit(survey(run))
    return 0


def register(reg) -> None:
    p = reg.add(
        "levels",
        mutating=False,
        help="show the folders with more entries than fill_threshold",
        sample=lambda d: [
            ["categories", "--init", "de"],
            ["start", str(d), "--set", "young_seconds=0", "fill_threshold=1"],
            ["plan", "{run}"],
            ["levels", "{run}"],
        ],
        shows_names=True,
    )
    p.add_argument("run")
    p.set_defaults(func=_levels)
