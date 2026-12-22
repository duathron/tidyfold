"""The `undo` command (A16): the journal backwards.

It needs `run.json`, `private/target.json` and the journal, nothing else (B2): no settings, no
category list, no `root_ok` and no protection rule can stop it. It keeps `O_NOFOLLOW`, the same
device and the identity of every object. The approval is emptied before the first step.

A move is taken back by `move_noreplace`; a removed folder is made again with its mode; a folder
tidyfold made is removed only if `apply.prune_eligible` says it is empty and it is still the same
object. Whatever changed in the meantime is reported and left alone, the rest goes on. A second
call goes on where the first stopped.
"""

import argparse
import os
import stat
import sys
from pathlib import Path

from tidyfold import apply, approve, cli, folders, fsguard, journal, plan
from tidyfold import run as runs


class _Undo:
    def __init__(self, root_fd: int, held, log: journal.Journal, report: apply.Report) -> None:
        self.root_fd, self.held, self.log, self.report = root_fd, held, log, report
        self.back = self.restored = self.removed = self.already = 0
        # dry run only
        self.now_at: dict[str, str] = {}  # path -> where the entry really still is
        self.restorable: set[str] = set()
        self.gone: dict[str, set[str]] = {}

    def _take_out(self, path: str) -> None:
        above, _, name = path.rpartition("/")
        self.gone.setdefault(above, set()).add(name)

    def move(self, line: journal.Line) -> str:
        at = self.now_at.get(line.dst, line.dst)
        there = journal.lookup(self.root_fd, at)
        home = journal.lookup(self.root_fd, line.src)
        entry = journal.record(
            "undo_move",
            src=line.src,
            dst=line.dst,
            dev=line.dev,
            ino=line.ino,
            kind=line.kind,
            size=line.size,
            mtime_ns=line.mtime_ns,
            whole=line.whole,
        )
        if there is None or not plan.same_identity(line, there):
            if home is not None and plan.same_identity(line, home):  # someone moved it back
                journal.change(self.log, entry, None)
                self.already += 1
                return ""
            return "vanished" if there is None else "changed"
        if home is not None:
            return "source_taken"
        above = line.src.rpartition("/")[0]
        if above and above not in self.restorable and journal.lookup(self.root_fd, above) is None:
            return "source_folder_missing"
        if self.held is None:
            journal.change(self.log, entry, None)
            self.now_at[line.src] = at
            self._take_out(line.dst)
        else:
            with (
                journal.parent(self.root_fd, at) as (from_fd, old),
                journal.parent(self.root_fd, line.src) as (to_fd, new),
            ):

                def act() -> None:
                    fsguard.move_noreplace(from_fd, old, to_fd, new)

                journal.change(self.log, entry, act)
            moved = journal.lookup(self.root_fd, line.src)
            if moved is None or not plan.same_identity(line, moved):
                return "swapped"
        self.back += 1
        return ""

    def mkdir(self, line: journal.Line) -> str:
        entry = journal.record("undo_mkdir", dst=line.dst, dev=line.dev, ino=line.ino)
        try:
            with journal.parent(self.root_fd, line.dst) as (parent_fd, name):
                st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != (line.dev, line.ino):
                    return "changed"
                with apply.child(parent_fd, name) as fd:
                    gone = self.gone.get(line.dst, ())
                    if not apply.prune_eligible(parent_fd, fd, gone=gone, restore=False):
                        return "not_empty"
                    apply.remove_folder(self.log, "undo_mkdir", parent_fd, fd, line.dst, self.held)
        except FileNotFoundError:
            journal.change(self.log, entry, None)  # someone removed it
            self.already += 1
            return ""
        self._take_out(line.dst)
        self.removed += 1
        return ""

    def rmdir(self, line: journal.Line) -> str:
        above = line.src.rpartition("/")[0]
        entry = journal.record(
            "undo_rmdir", src=line.src, dev=line.dev, ino=line.ino, mode=line.mode
        )
        if journal.lookup(self.root_fd, line.src) is not None:
            return "place_taken"
        if above and above not in self.restorable and journal.lookup(self.root_fd, above) is None:
            return "source_folder_missing"
        if self.held is None:
            journal.change(self.log, entry, None)
            self.restorable.add(line.src)
        else:
            with journal.parent(self.root_fd, line.src) as (parent_fd, name):

                def act() -> None:
                    fsguard.restore_dir(parent_fd, name, line.mode)

                def after() -> dict:
                    # restored only with its mode; else the intent stays open and is redone
                    st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    return {"mode": line.mode} if stat.S_IMODE(st.st_mode) == line.mode else {}

                try:
                    journal.change(self.log, entry, act, after=after)
                except FileExistsError:
                    raise
                except OSError as e:
                    if journal.stat_at(parent_fd, name) is None:
                        raise
                    # nothing may move into a half-made folder: the next call makes it again
                    raise journal.Stopped("a folder was only half restored; run undo again") from e
        self.restored += 1
        return ""

    def step(self, line: journal.Line) -> None:
        if self.held is not None:
            self.held.check()
        try:
            reason = getattr(self, line.op)(line)
        except (fsguard.NotDurable, fsguard.NoReplaceUnsupported):
            raise
        except folders.FolderRefused:
            reason = "folder_refused"
        except fsguard.NameRefused:
            reason = "name_refused"
        except OSError as e:
            reason = apply.reason_of(e)
        if reason:
            self.report.keep(line.src or line.dst, reason)


def _drop_half_restored(log: journal.Journal, root_fd: int) -> None:
    """A stop inside `restore_dir` can leave the empty folder with the wrong mode: take it away,
    so that the undo makes it again. Its open intent shows that it is ours."""
    for entry in journal.pending(log.entries):
        if entry["op"] != "undo_rmdir":
            continue
        try:
            with journal.parent(root_fd, entry["src"]) as (parent_fd, name):
                st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if not stat.S_ISDIR(st.st_mode) or stat.S_IMODE(st.st_mode) == entry["mode"]:
                    continue
                with apply.child(parent_fd, name) as fd:
                    if not apply.prune_eligible(parent_fd, fd, restore=False):
                        continue
                    if journal.listing(fd):
                        continue
                fsguard.rmdir_at(parent_fd, name, (st.st_dev, st.st_ino))
        except (FileNotFoundError, folders.FolderRefused):
            continue


def _undo_run(args: argparse.Namespace, run: runs.Bare, root_fd: int) -> dict:
    held = args.lock
    report = apply.Report(args.view)
    if held is not None:
        approve.clear(run.root, run)
    log = journal.Journal(run, root_fd, write=held is not None)
    if held is not None:
        _drop_half_restored(log, root_fd)
    for entry in journal.settle(log):
        report.keep(entry["src"] or entry["dst"], "unsettled")
    already = sum(e["op"] == "undo_move" and e["state"] == "done" for e in log.entries)
    undo = _Undo(root_fd, held, log, report)
    for entry in reversed(journal.effects(log.entries)):
        undo.step(journal.parse(entry))
    return report.payload(
        run,
        held,
        moved_back=undo.back,
        already_done=already + undo.already,
        folders_restored=undo.restored,
        folders_removed=undo.removed,
    )


def _undo(args: argparse.Namespace) -> int:
    run = runs.load_for_undo(apply.data_root(), args.run)
    runs.use_view(args, run)
    # the folder may have been renamed since: it is the object that counts
    real = apply.check_target(args, run, args.lock)
    with plan.hold(run):
        root_fd = folders.open_root(real, run.key)
        try:
            payload = _undo_run(args, run, root_fd)
        finally:
            os.close(root_fd)
    cli.emit(payload)
    return 0


def _sample(folder: Path) -> list[list[str]]:
    return [
        ["categories", "--init", "de"],
        ["start", str(folder), "--set", "young_seconds=0"],
        ["plan", "{run}"],
        *([["approve", "{run}"]] if sys.platform == "darwin" else []),
        ["move", str(folder), "--run", "{run}", "--confirm"],
        ["undo", str(folder), "--run", "{run}", "--confirm"],
    ]


def register(reg) -> None:
    p = reg.add(
        "undo",
        mutating=True,
        help="take back what move did (dry run without --confirm)",
        sample=_sample,
        shows_names=True,
    )
    p.add_argument("--run", required=True, metavar="RUN")
    p.set_defaults(func=_undo)
