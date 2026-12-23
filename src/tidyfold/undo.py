"""The `undo` command (A16): the journal backwards.

It needs `run.json`, `private/target.json` and the journal, nothing else (B2): no settings, no
category list, no `root_ok` and no protection rule can stop it. It keeps `O_NOFOLLOW`, the same
device and the identity of every object. The approval is emptied before the first step.

A move is taken back by `apply.shift`; a removed folder is made again with its mode; a folder
tidyfold made is removed only if `apply.prune_eligible` says it is empty and it is still the same
object. Whatever changed in the meantime is reported and left alone, the rest goes on. A second
call goes on where the first stopped.

A folder that is there with another mode (a stop inside the restore, or a folder the user made)
is never removed or changed: it is reported (`folder_mode_differs`, with the recorded mode), the
entries go back into it,
and a later call counts it as restored once the mode is right. A stop inside the restore can only
leave fewer permissions than recorded, never more.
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
        self.below = journal.Below(root_fd, virtual=held is None)

    def move(self, line: journal.Line) -> str:
        there = self.below.lookup(line.dst)
        home = self.below.lookup(line.src)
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
        if above and self.below.lookup(above) is None:
            return "source_folder_missing"
        if self.held is None:
            journal.change(self.log, entry, None)
            self.below.move(line.dst, line.src)
        else:
            apply.shift(
                self.log,
                entry,
                self.root_fd,
                line,
                (line.dst, self._folder_of(line.dst)),
                (line.src, self._folder_of(line.src)),
            )
        self.back += 1
        return ""

    def _folder_of(self, path: str) -> tuple[int, int]:
        with journal.parent(self.root_fd, path) as (fd, _):
            st = os.fstat(fd)
        return st.st_dev, st.st_ino

    def mkdir(self, line: journal.Line) -> str:
        entry = journal.record("undo_mkdir", dst=line.dst, dev=line.dev, ino=line.ino)
        try:
            real = self.below.real(line.dst)
            if real is None:
                raise FileNotFoundError
            with journal.parent(self.root_fd, real) as (parent_fd, name):
                st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                if not stat.S_ISDIR(st.st_mode) or (st.st_dev, st.st_ino) != (line.dev, line.ino):
                    return "changed"
                with apply.child(parent_fd, name) as fd:
                    there = self.below.listing(line.dst) if self.held is None else None
                    if not apply.prune_eligible(parent_fd, fd, there=there, restore=False):
                        return "not_empty"
                    apply.remove_folder(self.log, "undo_mkdir", parent_fd, fd, line.dst, self.held)
        except FileNotFoundError:
            journal.change(self.log, entry, None)  # someone removed it
            self.already += 1
            return ""
        self.below.remove(line.dst)
        self.removed += 1
        return ""

    def rmdir(self, line: journal.Line) -> str:
        above = line.src.rpartition("/")[0]
        entry = journal.record(
            "undo_rmdir", src=line.src, dev=line.dev, ino=line.ino, mode=line.mode
        )
        st = self.below.lookup(line.src)
        if st is not None:
            if not stat.S_ISDIR(st.st_mode):
                return "place_taken"
            if stat.S_IMODE(st.st_mode) != line.mode:
                return "folder_mode_differs"
            journal.change(self.log, entry, None)  # someone made it, or a stop after the mode
            self.already += 1
            return ""
        if above and self.below.lookup(above) is None:
            return "source_folder_missing"
        if self.held is None:
            journal.change(self.log, entry, None)
            self.below.mkdir(line.src, line.mode)
        else:
            with journal.parent(self.root_fd, line.src) as (parent_fd, name):

                def act() -> None:
                    fsguard.restore_dir(parent_fd, name, line.mode)

                def after() -> dict:
                    st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    return {"mode": line.mode} if stat.S_IMODE(st.st_mode) == line.mode else {}

                journal.change(self.log, entry, act, after=after)
        self.restored += 1
        return ""

    def step(self, line: journal.Line) -> None:
        if self.held is not None:
            self.held.check()
        seen = None
        try:
            reason = getattr(self, line.op)(line)
        except (fsguard.NotDurable, fsguard.NoReplaceUnsupported):
            raise
        except apply.MovedBack as e:
            reason = e.reason
        except journal.Stranded as e:
            reason, seen = "stranded", e.now
        except journal.Unsettled:
            reason = "unsettled"
        except folders.FolderRefused:
            reason = "folder_refused"
        except fsguard.NameRefused:
            reason = "name_refused"
        except OSError as e:
            reason = apply.reason_of(e)
        if reason:
            path = line.src or line.dst
            other = line.dst if line.op == "move" else None
            replaced = line.op != "move" or reason == "changed"
            now = seen or journal.whereabouts(
                self.root_fd, path, other, line.dev, line.ino, replaced=replaced, view=self.below
            )
            if now is None and reason in journal.LOST:
                now = journal.find(self.root_fd, line.dev, line.ino)
            mode = line.mode if reason == "folder_mode_differs" else None
            self.report.keep(path, reason, now, mode=mode)


def _undo_run(args: argparse.Namespace, run: runs.Bare, root_fd: int) -> dict:
    held = args.lock
    report = apply.Report(args.view)
    if held is not None:
        approve.clear(run.root, run)
    log = journal.Journal(run, root_fd, write=held is not None)
    for entry in journal.settle(log):
        report.unsettled(root_fd, entry)
    # entries that an earlier undo took back and no later move moved again
    last = {
        (e["src"], e["dev"], e["ino"]): e["op"]
        for e in log.entries
        if e["state"] == "done" and e["op"] in ("move", "undo_move")
    }
    already = sum(op == "undo_move" for op in last.values())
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
    run = runs.load_for_undo(apply.data_root(), args.run, args.target)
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
