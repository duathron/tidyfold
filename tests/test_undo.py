"""A16: the `undo` command, and row 5: a stop at every call of `move` and of `undo`."""

import contextlib
import errno
import json
import os
import re
import resource
import signal
import stat
import subprocess
import sys
import warnings
from pathlib import Path

import pytest
from test_apply import (
    MAC,
    MOVED,
    World,
    full_world,
    hook_rename,
    said,
    same_tree,
    snapshot,
)

from tidyfold import (
    approve,
    datafs,
    fsguard,
    journal,
    lock,
    plan,
    protect,
    review,
    strictjson,
    taxonomy,
    volume,
)
from tidyfold import undo as undo_module


@pytest.fixture
def world(tmp_path, capfd, monkeypatch):
    return World(tmp_path, capfd, monkeypatch)


def moved_world(world):
    start = full_world(world)
    got = world.move()
    assert got["moved"] == 4 and got["folders_removed"] == 1, got
    return start


# what may have changed meanwhile


def test_undo_needs_no_settings_no_lists_and_no_protection(world):
    """T18."""
    start = moved_world(world)
    (world.root / "data" / "config.json").write_text("broken{")
    (world.root / "data" / "categories.json").write_text("[]")
    (world.run.root / world.run.rel / "private" / "overrides.json").write_text("x")
    for module, name in ((protect, "protection"), (protect, "root_ok"), (taxonomy, "load")):
        world.monkeypatch.setattr(module, name, lambda *a, **k: pytest.fail("used by undo"))
    (world.target / "Dokumente" / ".git").mkdir()
    got = world.undo()
    assert got["moved_back"] == 4 and got["left"] == [
        {"name": "Dokumente", "reason": "not_empty", "now": "Dokumente"}
    ]
    os.rmdir(world.target / "Dokumente" / ".git")
    assert world.undo()["folders_removed"] == 1
    same_tree(world.tree(), start, remade=("Inbox",))


def test_undo_works_after_the_target_was_renamed(world):
    start = moved_world(world)
    os.rename(world.target, world.tmp / "renamed")
    world.undo(target=world.tmp / "renamed")
    same_tree(snapshot(world.tmp / "renamed"), start, remade=("Inbox",))


@pytest.mark.parametrize("kind", ["changed", "vanished", "replaced", "source_taken"])
def test_what_changed_is_reported_and_left_and_the_rest_goes_on(world, kind):
    moved_world(world)
    path = world.target / "Dokumente" / "a.txt"
    if kind == "changed":
        path.write_text("edited later")
    elif kind == "vanished":
        os.rename(path, world.tmp / "elsewhere")
    elif kind == "replaced":
        os.rename(path, world.tmp / "elsewhere")
        path.write_text("a.txt")
    else:
        (world.target / "a.txt").write_text("new one")
    got = world.undo()
    reason = "changed" if kind == "replaced" else kind
    assert got["moved_back"] == 3, got
    now = None if kind == "vanished" else "Dokumente/a.txt"
    assert {"name": "a.txt", "reason": reason, "now": now} in got["left"]
    held = {"name": "Dokumente", "reason": "not_empty", "now": "Dokumente"}
    assert held in got["left"] or kind == "vanished"
    if kind == "source_taken":
        assert (world.target / "a.txt").read_text() == "new one" and path.read_text() == "a.txt"


def test_entry_moved_back_by_hand_counts_as_done(world):
    moved_world(world)
    os.rename(world.target / "Dokumente" / "a.txt", world.target / "a.txt")
    got = world.undo()
    assert (got["moved_back"], got["already_done"], got["left"]) == (3, 1, [])


def test_made_folder_that_is_another_one_now_is_left(world):
    moved_world(world)
    fotos = world.target / "Medien" / "Fotos"
    os.rename(fotos, world.target / "Medien" / "Alt")
    fotos.mkdir()
    got = world.undo()
    assert {"name": "Medien/Fotos", "reason": "changed", "now": "Medien/Fotos"} in got[
        "left"
    ] and fotos.is_dir()


def test_made_folder_with_a_tag_is_left(world):
    moved_world(world)
    folder = world.target / "Dokumente"
    if MAC:
        assert os.system(f"/usr/bin/xattr -w user.probe wert '{folder}'") == 0
    else:
        os.setxattr(folder, "user.probe", b"wert")
    got = world.undo()
    assert (
        got["left"] == [{"name": "Dokumente", "reason": "not_empty", "now": "Dokumente"}]
        and folder.is_dir()
    )


def test_made_folder_with_ds_store_is_removed(world):
    start = moved_world(world)
    (world.target / "Dokumente" / ".DS_Store").write_text("")
    assert world.undo()["left"] == []
    same_tree(world.tree(), start, remade=("Inbox",))


def test_whole_folder_changed_inside_still_goes_back(world):
    """T28."""
    start = moved_world(world)
    (world.target / "Dokumente" / "Album" / ".DS_Store").write_text("finder")
    assert world.undo()["left"] == []
    same_tree(world.tree(), start, remade=("Inbox",))


def test_place_of_a_removed_folder_taken_by_a_file(world):
    moved_world(world)
    (world.target / "Inbox").write_text("now a file")
    got = world.undo()
    assert {"name": "Inbox", "reason": "place_taken", "now": "Inbox"} in got["left"]
    assert (world.target / "Inbox").read_text() == "now a file"
    assert (world.target / "Dokumente" / "d.txt").exists()


def test_dry_run_reports_what_the_undo_does_and_changes_nothing(world):
    moved_world(world)
    before = world.tree()
    lines = len(world.journal())
    with world.monkeypatch.context() as patch:
        for name in ("move_noreplace", "rmdir_at", "unlink_ds_store", "restore_dir"):
            patch.setattr(fsguard, name, lambda *a, **k: pytest.fail("write in dry run"))
        patch.setattr(approve, "clear", lambda *a: pytest.fail("approval cleared in dry run"))
        dry = world.undo(confirm=False)
    assert world.tree() == before and len(world.journal()) == lines
    real = world.undo()
    assert dry.keys() == real.keys()
    for key in ("moved_back", "folders_restored", "folders_removed", "left", "already_done"):
        assert dry[key] == real[key], key


def test_the_approval_is_empty_before_the_first_step(world):
    """T21."""
    moved_world(world)

    seen = []

    def look(*args):
        seen.append(1)
        record = world.run.root / world.run.rel / "private" / "approval.json"
        seen.append(strictjson.loads(record.read_bytes())["digests"])
        raise fsguard.NotDurable

    world.monkeypatch.setattr(fsguard, "restore_dir", look)
    world.undo(rc=2)
    assert seen == [1, []]


def test_move_after_undo_needs_a_new_approval(world):
    """T21."""
    moved_world(world)
    world.undo()
    before = world.tree()
    got = world.move()
    assert got["moved"] == 0 and world.tree() == before


def test_two_runs_of_move_are_undone_newest_first(world):
    """T20: level 1, then level 2 inside the folder moved into, then back."""
    world.put("x.jpg")
    start = world.tree()
    world.ready()
    assert world.move()["moved"] == 1
    world.subcategories()
    world.plan()
    world.approve()
    assert world.move()["moved"] == 1
    assert (world.target / "Medien" / "Fotos" / "x.jpg").exists()
    got = world.undo(confirm=False)
    assert (got["moved_back"], got["folders_removed"], got["left"]) == (2, 2, [])
    got = world.undo()
    assert (got["moved_back"], got["folders_removed"], got["left"]) == (2, 2, [])
    same_tree(world.tree(), start)


def test_private_mode_shows_no_name(world):
    world.put("geheim.txt")
    world.ready()
    world.move()
    world.put("geheim.txt", "new")
    got = world.cli("--private-names", "undo", str(world.target), "--run", world.run.id)
    assert "geheim" not in json.dumps(got) and got["left"]


def test_stop_before_the_mode_keeps_the_folder_and_reports_it(world):
    """A stop inside the restore: nothing is removed; the right mode ends the report."""
    start = moved_world(world)
    real = fsguard.restore_dir

    def stops_before_the_mode(fd, name, mode):
        os.mkdir(name, 0o700, dir_fd=fd)
        raise KeyboardInterrupt

    world.monkeypatch.setattr(fsguard, "restore_dir", stops_before_the_mode)
    world.undo(rc=130)
    world.monkeypatch.setattr(fsguard, "restore_dir", real)
    made = os.stat(world.target / "Inbox").st_ino
    dry = world.undo(confirm=False)
    got = world.undo()
    kept = [{"name": "Inbox", "reason": "folder_mode_differs", "now": "Inbox", "mode": "0770"}]
    assert dry["left"] == kept and got["left"] == kept and got["moved_back"] == 4
    assert os.stat(world.target / "Inbox").st_ino == made  # the folder that was there
    assert (world.target / "Inbox/d.txt").exists()
    assert world.undo()["left"] == kept  # said again, nothing changed
    os.chmod(world.target / "Inbox", 0o770)
    again = world.undo()
    assert again["left"] == [] and again["already_done"] >= 1
    same_tree(world.tree(), start, remade=("Inbox",))


def test_restore_that_could_not_set_the_mode_is_reported(world):
    moved_world(world)

    def fails(fd, mode):
        raise OSError(errno.EIO, "io")

    mask = os.umask(0o022)  # without the fchmod the umask decides what mode is left
    try:
        with world.monkeypatch.context() as patch:
            patch.setattr(os, "fchmod", fails)
            world.undo(rc=2)
    finally:
        os.umask(mask)
    assert not (world.target / "Inbox/d.txt").exists()  # nothing moves on after that stop
    got = world.undo()
    assert got["reasons"] == {"folder_mode_differs": 1} and got["moved_back"] == 4


@pytest.mark.parametrize("mode", [0o700, 0o770])
def test_a_folder_the_user_made_in_the_gap_is_never_removed(world, mode):
    """The stop is before the mkdir; the folder found later is the user's."""
    moved_world(world)
    real = fsguard.restore_dir

    def stops(fd, name, wanted):
        raise KeyboardInterrupt

    world.monkeypatch.setattr(fsguard, "restore_dir", stops)
    world.undo(rc=130)
    world.monkeypatch.setattr(fsguard, "restore_dir", real)
    mine = world.target / "Inbox"
    mine.mkdir()
    os.chmod(mine, mode)
    before = os.stat(mine)
    got = world.undo()
    after = os.stat(mine)
    assert (after.st_ino, after.st_mode) == (before.st_ino, before.st_mode)
    wanted = {} if mode == 0o770 else {"folder_mode_differs": 1}
    assert got["reasons"] == wanted and (mine / "d.txt").exists()


# the one rename, taken back the same way


@pytest.mark.parametrize("what", ["nothing", "folder_leaves", "swapped"])
def test_undo_says_done_only_for_a_move_that_holds(world, what):
    start = moved_world(world)
    box, away = world.target / "Inbox", world.tmp / "away"
    moved = world.target / "Dokumente" / "d.txt"

    def around(do):
        if what == "folder_leaves":
            os.rename(box, away)
        elif what == "swapped":
            os.rename(moved, world.tmp / "kept")
            moved.write_text("intruder")
        return do()

    hook_rename(world, around, "d.txt")
    got = world.undo()
    if what == "nothing":
        assert got["left"] == []
        same_tree(world.tree(), start, remade=("Inbox",))
        return
    reason = "folder_changed" if what == "folder_leaves" else "swapped"
    assert got["moved_back"] == 3, got
    # after a swap ours is nowhere to be found: what lies there is not it
    now = "Dokumente/d.txt" if what == "folder_leaves" else None
    assert {"name": "Inbox/d.txt", "reason": reason, "now": now} in got["left"]
    states_ = [
        e["state"] for e in world.journal() if e["op"] == "undo_move" and e["src"] == "Inbox/d.txt"
    ]
    assert states_ == ["intent", "failed"] and moved.exists()
    # a second undo tries again
    if what == "folder_leaves":
        assert os.listdir(away) == []
        os.rename(away, box)
    else:
        os.replace(world.tmp / "kept", moved)
    assert world.undo()["left"] == []
    same_tree(world.tree(), start, remade=("Inbox",))


@pytest.mark.parametrize("lost", [False, True])
def test_lock_is_checked_before_every_step_of_an_undo(world, lost):
    moved_world(world)
    real = undo_module._Undo.step

    def step(self, line):
        real(self, line)

        def check():
            raise lock.LockError("own lock file lost")

        if lost:
            self.held.check = check

    world.monkeypatch.setattr(undo_module._Undo, "step", step)
    world.undo(rc=2 if lost else 0)
    assert sum(e["op"].startswith("undo_") and e["state"] == "done" for e in world.journal()) == (
        1 if lost else 7
    )


@pytest.mark.parametrize("how", ["not_edited", "in_place", "atomic_save"])
def test_entry_edited_after_a_stop_right_after_the_rename(world, how):
    world.put("a.txt")
    world.ready()

    def around(do):
        do()
        raise KeyboardInterrupt  # the line after the rename was never written

    hook_rename(world, around)
    world.move(rc=130)
    moved = world.target / "Dokumente" / "a.txt"
    if how == "in_place":
        with open(moved, "a") as f:
            f.write(" more")
    elif how == "atomic_save":
        (world.tmp / "new").write_text("saved")
        os.replace(world.tmp / "new", moved)
    got = world.undo()
    states_ = [e["state"] for e in world.journal() if e["op"] == "move"]
    if how == "not_edited":
        assert got["moved_back"] == 1 and states_ == ["intent", "done"]
        return
    reason = "changed" if how == "in_place" else "unsettled_replaced"
    assert states_ == (["intent", "done"] if how == "in_place" else ["intent"])
    assert got["moved_back"] == 0
    assert {"name": "a.txt", "reason": reason, "now": "Dokumente/a.txt"} in got["left"], got
    assert moved.exists() and not (world.target / "a.txt").exists()


@pytest.mark.parametrize("private", [False, True])
def test_a_private_run_keeps_names_back_without_the_option(world, private):
    world.put("geheim.txt")
    world.put("zweites-geheim.txt")
    world.start(private=private)
    world.plan()
    world.approve()
    world.put("Dokumente/zweites-geheim.txt", "other")
    moved = world.move()
    with open(world.target / "Dokumente" / "geheim.txt", "a") as f:
        f.write("edited")
    back = world.undo()
    assert moved["left"] and back["left"]
    said = json.dumps([moved["left"], back["left"]])
    assert ("geheim" in said) != private, said


def test_entry_moved_back_by_hand_is_journalled_and_not_counted_twice(world):
    moved_world(world)
    os.rename(world.target / "Dokumente" / "a.txt", world.target / "a.txt")
    world.undo()
    lines = [e for e in world.journal() if e["op"] == "undo_move" and e["src"] == "a.txt"]
    assert [e["state"] for e in lines] == ["intent", "done"]
    again = world.undo()
    assert (again["moved_back"], again["already_done"], again["left"]) == (0, 4, [])


def test_already_done_counts_what_is_still_taken_back(world):
    """A second cycle: what was moved again is not "already" back."""
    world.put("a.txt")
    world.put("b.txt")
    world.ready()
    world.move()
    assert world.undo()["already_done"] == 0
    assert world.undo()["already_done"] == 2
    world.plan()
    world.approve()
    assert world.move()["moved"] == 2
    assert world.undo(confirm=False)["already_done"] == 0
    assert world.undo()["already_done"] == 0


@pytest.mark.parametrize("fails", [False, True])
def test_folder_whose_parent_could_not_be_restored(world, fails):
    world.put("Alt/Neu/a.txt")
    world.start()
    world.answer("Alt", "open")
    world.answer("Alt/Neu", "open")
    world.plan()
    world.approve()
    world.move()
    real = fsguard.restore_dir

    def restore(fd, name, mode):
        if fails and name == "Alt":
            raise PermissionError(errno.EACCES, "no")
        return real(fd, name, mode)

    world.monkeypatch.setattr(fsguard, "restore_dir", restore)
    got = world.undo()
    if not fails:
        assert got["left"] == []
        return
    assert {"name": "Alt", "reason": "not_permitted", "now": None} in got["left"], got
    assert {"name": "Alt/Neu", "reason": "source_folder_missing", "now": None} in got["left"]


def test_made_folder_with_mode_bits_is_still_removed(world):
    """A folder tidyfold made needs no restore, so its mode does not matter."""
    start = moved_world(world)
    os.chmod(world.target / "Dokumente", 0o1755)
    assert world.undo()["left"] == []
    same_tree(world.tree(), start, remade=("Inbox",))


def test_unsettled_folder_removal_is_reported_by_its_path(world):
    moved_world(world)
    real = fsguard.rmdir_at

    def stops(*args):
        raise KeyboardInterrupt

    world.monkeypatch.setattr(fsguard, "rmdir_at", stops)
    world.undo(rc=130)
    world.monkeypatch.setattr(fsguard, "rmdir_at", real)
    (line,) = journal.pending(world.journal())
    os.rename(world.target / line["dst"], world.tmp / "old")
    (world.target / line["dst"]).mkdir()
    got = world.undo()
    wanted = {"name": line["dst"], "reason": "unsettled", "now": line["dst"]}
    assert wanted in got["left"], got


# round 2: dry and real agree on names the volume treats as one


@pytest.mark.parametrize(
    ("first", "second"),
    [("a.txt", "A.txt"), ("\u00e9.txt", "e\u0301.txt")],
    ids=["case", "unicode-form"],
)
def test_dry_undo_judges_names_as_the_volume_does(world, first, second):
    world.put(first, "one")
    world.ready()
    world.move()
    world.put(second, "two")
    world.plan()
    (row,) = [r for r in review.effective_rows(world.run) if r.src == second]
    world.cli("answer", world.run.id, "--row", str(row.n), "--to", "Medien")
    world.approve()
    assert world.move()["moved"] == 1
    dry = world.undo(confirm=False)
    real = world.undo()
    assert said(dry) == said(real), (dry, real)
    contents = sorted(p.read_text() for p in world.target.rglob("*") if p.is_file())
    assert contents == ["one", "two"]


@pytest.mark.parametrize("kind", ["stranded", "unsettled"])
def test_one_entry_that_cannot_be_dealt_with_does_not_stop_undo(world, kind):
    moved_world(world)
    end = world.target / "Dokumente" / "d.txt"
    if kind == "stranded":

        def around(do):
            got = do()
            os.rename(world.target / "Inbox" / "d.txt", world.tmp / "d.txt")
            (world.target / "Inbox" / "d.txt").write_text("newcomer")
            end.write_text("another newcomer")  # the way back is taken
            return got

        hook_rename(world, around, "d.txt")
    else:

        def stops(*args):
            raise KeyboardInterrupt

        real = fsguard.move_noreplace
        world.monkeypatch.setattr(fsguard, "move_noreplace", stops)
        world.undo(rc=130)
        world.monkeypatch.setattr(fsguard, "move_noreplace", real)
        assert len(journal.pending(world.journal())) == 1
        world.monkeypatch.setitem(journal._SETTLE, "undo_move", lambda fd, line: None)
    got = world.undo()
    assert got["reasons"][kind] == 1 and got["moved_back"] == 3, got


def test_undo_says_where_an_entry_went_that_it_could_not_take_back(world):
    moved_world(world)
    away = world.tmp / "away"

    def around(do):
        os.rename(world.target / "Inbox", away)
        got = do()
        (world.target / "Dokumente" / "d.txt").write_text("newcomer")  # the way back is taken
        return got

    hook_rename(world, around, "d.txt")
    got = world.undo()
    wanted = {
        "name": "Inbox/d.txt",
        "reason": "stranded",
        "now": os.path.realpath(away / "d.txt"),
        "outside_target": True,
    }
    assert wanted in got["left"], got


def test_undo_with_the_source_folder_taken_away_takes_the_entry_back_into_it(world):
    moved_world(world)
    docs, away = world.target / "Dokumente", world.tmp / "docs"

    def around(do):
        os.rename(docs, away)
        return do()

    hook_rename(world, around, "d.txt")
    got = world.undo()
    wanted = {
        "name": "Inbox/d.txt",
        "reason": "stranded",
        "now": os.path.realpath(away / "d.txt"),
        "outside_target": True,
    }
    assert wanted in got["left"], got
    assert (away / "d.txt").exists() and not (world.target / "Inbox" / "d.txt").exists()
    assert len(journal.pending(world.journal())) == 1
    os.rename(away, docs)
    world.undo()  # the path leads there again: closed as not moved, then taken back
    assert (world.target / "Inbox" / "d.txt").exists() and not journal.pending(world.journal())


@pytest.mark.parametrize("deep", [False, True])
def test_one_lost_entry_does_not_keep_undo_from_the_rest(world, deep):
    moved_world(world)
    outside = world.tmp / "outside"
    outside.mkdir()
    (outside / "mine.txt").write_text("x")
    os.symlink(outside, world.target / "shortcut")
    if deep:  # deeper than the descriptors a walk could hold
        os.makedirs(world.target / "/".join(["n"] * 150))

    def stops(*args):
        raise KeyboardInterrupt

    real = fsguard.move_noreplace
    world.monkeypatch.setattr(fsguard, "move_noreplace", stops)
    world.undo(rc=130)  # an intent stays open
    world.monkeypatch.setattr(fsguard, "move_noreplace", real)
    (line,) = journal.pending(world.journal())
    os.rename(world.target / line["dst"], world.tmp / "gone")  # and its entry is lost

    opened_folders = []
    real_open = os.open

    def watched(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        opened_folders.append(os.fstat(fd).st_ino)
        return fd

    world.monkeypatch.setattr(os, "open", watched)
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    used = os.open(os.devnull, os.O_RDONLY)
    os.close(used)
    resource.setrlimit(resource.RLIMIT_NOFILE, (used + 40, hard))
    try:
        got = world.undo()
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
    assert got["moved_back"] == 3, got
    lost = [i for i in got["left"] if i["reason"] == "unsettled_replaced"]
    lost += [i for i in got["left"] if i["reason"] == "unsettled"]
    assert [i["now"] for i in lost] == [None], got
    assert os.lstat(outside).st_ino not in opened_folders


def test_undo_finds_the_renamed_target_after_the_volume_got_another_number(world):
    world.monkeypatch.setattr(volume, "identity", lambda fd: "vol-a")
    start = moved_world(world)
    stored = world.run.root / world.run.rel / "private" / "target.json"
    data = json.loads(stored.read_text())
    stored.write_text(json.dumps({**data, "dev": data["dev"] + 1000}))
    os.rename(world.target, world.tmp / "renamed")
    assert world.undo(target=world.tmp / "renamed")["moved_back"] == 4
    same_tree(snapshot(world.tmp / "renamed"), start, remade=("Inbox",))


def test_folder_someone_made_again_is_journalled_as_restored(world):
    moved_world(world)
    (world.target / "Inbox").mkdir()
    os.chmod(world.target / "Inbox", 0o770)
    got = world.undo()
    assert got["left"] == [] and got["folders_restored"] == 0, got
    lines = [e["state"] for e in world.journal() if e["op"] == "undo_rmdir"]
    assert lines == ["intent", "done"]


# row 5: stop at every call


class Capture:
    """Stands in for `capfd` in a forked process: fds 1 and 2 go to files."""

    def __init__(self, folder):
        self.files = []
        for fd in (1, 2):
            path = folder / f"fd{fd}"
            out = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
            os.dup2(out, fd)
            self.files.append([path, 0])
        sys.stdout = os.fdopen(1, "w", closefd=False)
        sys.stderr = os.fdopen(2, "w", closefd=False)

    def readouterr(self):
        sys.stderr.flush()
        out = []
        for entry in self.files:
            data = entry[0].read_bytes()
            out.append(data[entry[1] :].decode("utf-8", "surrogateescape"))
            entry[1] = len(data)
        return out


CALLS = (
    (os, ("open", "stat", "fstat", "listdir", "mkdir", "rmdir", "unlink", "replace", "link",
          "fchmod", "write", "ftruncate", "access")),
    (datafs, ("append", "atomic_write", "read", "durable_fsync")),
)  # fmt: skip


class Inject:
    """Counts the calls made while the command holds the run, and fails call number `at`.

    With `note`, nothing fails: `note(name, raised)` is told of every call once it is over.
    """

    def __init__(self, at, mode, note=None):
        self.at, self.mode, self.count, self.on, self.note = at, mode, 0, False, note

    def wrap(self, real, name):
        def call(*args, **kwargs):
            if not self.on:
                return real(*args, **kwargs)
            here, self.count = self.count, self.count + 1
            if self.note is not None:
                raised = True
                try:
                    got = real(*args, **kwargs)
                    raised = False
                finally:
                    self.on = False
                    self.note(name, raised)
                    self.on = True
                return got
            if here != self.at:
                return real(*args, **kwargs)
            if self.mode == "before":
                raise OSError(errno.EIO, "injected")
            real(*args, **kwargs)
            if self.mode == "after":
                raise OSError(errno.EIO, "injected")
            os._exit(77)  # "killed": the call happened, nothing after it did

        return call

    def install(self):
        for module, names_ in CALLS:
            for name in names_:
                full = f"{module.__name__.rpartition('.')[2]}.{name}"
                setattr(module, name, self.wrap(getattr(module, name), full))
        native = fsguard._native
        fsguard._native = lambda: self.wrap(native(), "rename")
        hold = plan.hold

        @contextlib.contextmanager
        def counted(run):
            with hold(run):
                self.on = True
                try:
                    yield
                finally:
                    self.on = False

        plan.hold = counted


def _limit(seconds):
    """The child's own time limit: the kernel ends it (`faulthandler` hangs after a fork)."""
    signal.signal(signal.SIGALRM, signal.SIG_DFL)
    signal.alarm(seconds)


def forked(work, seconds=30):
    """Run `work` in a child process; returns its exit code."""
    pid = os.fork()
    if pid == 0:
        code = 70
        try:
            _limit(seconds)
            work()
            code = 0
        finally:
            os._exit(code)
    return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


def files(tree):
    """(inode, content) of every file: what must never be lost or doubled."""
    return sorted((v[3], v[2]) for v in tree.values() if stat.S_ISREG(v[0]))


def sweep_world(world):
    """`full_world`, and a link, and a folder opened inside an opened folder."""
    start = full_world(world)
    os.symlink("a.txt", world.target / "ln.txt")
    world.put("Alt/Neu/n.txt")
    start = world.tree()
    world.answer("Alt", "open")
    world.answer("Alt/Neu", "open")
    world.plan()
    world.approve()
    return start


GOES = (  # where `move` takes what
    ("Dokumente/a.txt", "a.txt"),
    ("Dokumente/Album", "Album"),
    ("Dokumente/Album/eins.bin", "Album/eins.bin"),
    ("Dokumente/d.txt", "Inbox/d.txt"),
    ("Dokumente/ln.txt", "ln.txt"),
    ("Dokumente/n.txt", "Alt/Neu/n.txt"),
    ("Medien", "Medien"),
    ("Medien/Fotos/x.jpg", "Medien/x.jpg"),
)
ENTRIES = 6  # what `move` moves
REMOVED = ("Inbox", "Alt", "Alt/Neu")  # opened, emptied, made again by `undo`


def check_moved(world, start):
    now = snapshot(world.target, probes=False)
    assert sorted(now) == sorted([*MOVED, "Dokumente/ln.txt", "Dokumente/n.txt"]), sorted(now)
    for rel, source in GOES:
        assert now[rel][2:] == start[source][2:], rel


def times(world):
    """The mtime of every file and link."""
    out = []
    for full, st, _ in walk(world.target):
        finder = os.path.basename(full).startswith((".DS_Store", ".tidyfold-probe-"))
        if not stat.S_ISDIR(st.st_mode) and not finder:
            out.append((st.st_ino, st.st_mtime_ns))
    return sorted(out)


# Which scenarios say something new. Both rules compare what is on the disk, and a command that
# starts later (the recovery) sees nothing else.
#
# - "after": call k is done and raises. If it changed nothing on the disk, the command cannot
#   tell it from "before" at the same call: the same error at the same place on the same disk.
#   "before" runs every call, so "after" runs the calls that changed something.
# - "kill": the process is gone after call k. Calls that changed nothing leave the disk of the
#   call before them, so one kill per disk state covers every boundary (`states`).
# - any mode: once the stopped command has ended, a disk that reads like one already recovered
#   (same entries, same file contents; object numbers, times and the run id by what they stand
#   for) is not recovered a second time.


def walk(*tops):
    for top in tops:
        for base, dirs, found in os.walk(top):
            dirs.sort()
            for name in sorted(dirs + found):
                full = os.path.join(base, name)
                st = os.lstat(full)
                data = os.fsencode(os.readlink(full)) if stat.S_ISLNK(st.st_mode) else b""
                if stat.S_ISREG(st.st_mode):
                    with open(full, "rb") as f:
                        data = f.read()
                yield full, st, data


def state_of(folder):
    """The disk as it is, exactly."""
    return tuple(
        (full, st.st_mode, st.st_ino, st.st_size, st.st_mtime_ns, data)
        for full, st, data in walk(folder / "target", folder / "data", folder / "home")
    )


def labels_of(folder):
    """The numbers that differ between two set-ups, named after the entry they belong to."""
    labels = {}
    for full, st, _ in walk(folder / "target"):
        rel = os.path.relpath(full, folder).encode(errors="surrogateescape")
        labels[str(st.st_ino).encode()] = b"<ino " + rel + b">"
        labels[str(st.st_mtime_ns).encode()] = b"<mtime " + rel + b">"
    return labels


def alike(folder, labels, run_id):
    """The disk with what differs between two set-ups replaced by what it stands for."""

    def plain(data):
        data = data.replace(str(folder).encode(), b"<folder>").replace(run_id.encode(), b"<run>")
        data = re.sub(rb"\d{4}-\d\d-\d\dT[0-9:.+]+Z?", b"<time>", data)
        data = re.sub(rb"[0-9a-f]{16,}", b"<hex>", data)
        data = re.sub(rb'"pid": \d+', b'"pid": "<pid>"', data)  # the lock's record
        return re.sub(rb"\d{7,}", lambda m: labels.get(m[0], b"<number>"), data)

    out = []
    for full, st, data in walk(folder / "target", folder / "data", folder / "home"):
        number = str(st.st_ino).encode()
        when = str(st.st_mtime_ns).encode()
        out.append(
            (
                plain(os.fsencode(full)),
                st.st_mode,
                labels.get(number, b"<made>") if full.startswith(f"{folder}/target/") else b"",
                labels.get(when, b"<changed>") if not stat.S_ISDIR(st.st_mode) else b"",
                plain(data),
            )
        )
    return tuple(out)


def scenario(folder, capture, command, at, mode, recovery, seen=None, note=None):
    """Set a world up, stop `command` at call `at`, let the next call finish and compare.

    `seen` holds the disks already recovered from. Returns the number of calls counted, or None
    for a killed command.
    """
    folder.mkdir(parents=True)
    for name, path in (("HOME", folder / "home"), ("TIDYFOLD_DATA_DIR", folder / "data")):
        path.mkdir()
        os.environ[name] = str(path)
    world = World(folder, capture, pytest.MonkeyPatch())
    start = sweep_world(world)
    began = times(world)
    if command == "undo":
        world.move()
    labels = labels_of(folder)
    count_file = folder / "count"

    def interrupted():
        told = None if note is None else (lambda name, raised: note(folder, name, raised))
        inject = Inject(at, mode, told)
        inject.install()
        try:
            world.cli(command, str(world.target), "--run", world.run.id, "--confirm")
        except AssertionError:
            pass  # an injected error may end the command with a fixed text
        count_file.write_text(str(inject.count))

    code = forked(interrupted)
    assert code in (0, 77), code
    total = int(count_file.read_text()) if code == 0 else None
    capture.readouterr()
    now = snapshot(world.target, probes=False)
    assert files(now) == files(start), "lost or doubled right after the stop"
    if seen is not None:
        here = alike(folder, labels, world.run.id)
        if here in seen:
            return total
    if command == "move" and recovery == "again":
        got = world.move()
        assert got["moved"] + got["already_done"] == ENTRIES and got["left"] == [], got
        check_moved(world, start)
    got = world.undo()
    if got["left"]:  # a stop inside the restore of a folder: it is kept, with fewer rights
        name = got["left"][0]["name"]
        mode = f"{stat.S_IMODE(start[name][1]):04o}"
        kept = {"name": name, "reason": "folder_mode_differs", "now": name, "mode": mode}
        assert name in REMOVED and got["left"] == [kept], got
        wanted = stat.S_IMODE(start[name][1])
        assert stat.S_IMODE(os.lstat(world.target / name).st_mode) & ~wanted == 0, "more rights"
        assert files(snapshot(world.target, probes=False)) == files(start)
        os.chmod(world.target / name, wanted)
        got = world.undo()
        assert got["left"] == [], got
    same_tree(snapshot(world.target, probes=False), start, remade=REMOVED)
    assert times(world) == began
    assert journal.pending(world.journal()) == [], "an intent stays open"
    if seen is not None:
        seen.add(here)
    return total


def calls_of(folder, capture, command):
    """Every call of an undisturbed `command`: [(name, it raised, it changed the disk)]."""
    calls, last = [], []

    def note(where, name, raised):
        now = state_of(where)
        calls.append((name, raised, not last or now != last[0]))
        last[:] = [now]
        (folder.parent / "calls").write_text(json.dumps(calls))

    scenario(folder, capture, command, -1, "kill", "undo", note=note)
    return [tuple(c) for c in json.loads((folder.parent / "calls").read_text())]


def states(calls, mode):
    """The boundaries to run: every one that can end differently from all others."""
    raising = [i for i, (_, raised, _) in enumerate(calls) if raised]
    if mode == "before":
        return list(range(len(calls)))
    # a call that raised by itself: nothing is injected, the command runs as it always does
    once = raising[:1]
    if mode == "after":
        return sorted(
            [i for i, (_, raised, changed) in enumerate(calls) if changed and not raised] + once
        )
    # killed: the first boundary of each disk state
    keep, state = [], 0
    done = set()
    for i, (_, raised, changed) in enumerate(calls):
        state += changed
        if not raised and state not in done:
            done.add(state)
            keep.append(i)
    return sorted(keep + once)


WORKERS = 4
SHARDS = 8


def quick_and_apart():
    """For a forked sweep process: a stopped process loses no written data, so syncing only
    costs time, and the lock lives in the HOME of the scenario."""
    datafs.durable_fsync = lambda fd: None
    lock._home = lambda: os.environ["HOME"]
    approve.dialog = lambda text: True


_MAPS: dict = {}

# The sweep forks for every stop. A fork in a process with more than one thread can deadlock, and
# the test process may have threads by then (other tests start them). So the forking is done in a
# fresh interpreter, which runs one of the two jobs below and nothing else.


def fresh(job, *args):
    """Start `job(*args)` in a fresh interpreter; `args` go as JSON."""
    code = "import sys, test_undo; test_undo.run_job(*sys.argv[1:])"
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(sys.path), PYTHONDONTWRITEBYTECODE="1")
    argv = [sys.executable, "-c", code, job.__name__, json.dumps(args)]
    return subprocess.Popen(argv, env=env)


def run_job(name, args):
    """In the fresh interpreter; any thread at a fork there is a failure."""
    _limit(280)
    quick_and_apart()
    with warnings.catch_warnings(record=True) as warned:
        warnings.simplefilter("always")
        globals()[name](*json.loads(args))
    threads = [str(w.message) for w in warned if "multi-threaded" in str(w.message)]
    assert not threads, threads[:1]


def done(children):
    """Exit codes of `children`; none is left running."""
    try:
        return [child.wait(timeout=290) for child in children]
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()


def map_job(tmp_path, command):
    tmp_path = Path(tmp_path)
    capture = Capture(tmp_path)
    calls_of(tmp_path / "map", capture, command)


def mapped(command, tmp_path_factory):
    """The calls of `command`, taken in a child; once per process for all shards."""
    if command in _MAPS:
        return _MAPS[command]
    tmp_path = tmp_path_factory.mktemp(f"map-{command}")
    assert done([fresh(map_job, str(tmp_path), command)]) == [0], (tmp_path / "fd2").read_text()
    _MAPS[command] = [tuple(c) for c in json.loads((tmp_path / "calls").read_text())]
    return _MAPS[command]


def sweep_job(tmp_path, command, at_calls, mode, recovery, w):
    """The boundaries `at_calls`, one after the other; failures are written for the parent."""
    tmp_path = Path(tmp_path)
    folder = tmp_path / f"w{w}"
    folder.mkdir()
    capture = Capture(folder)
    seen = set()
    for at in at_calls:
        try:
            scenario(folder / str(at), capture, command, at, mode, recovery, seen=seen)
        except BaseException as e:  # noqa: BLE001 - reported by the parent
            with open(tmp_path / "failures", "a") as f:
                f.write(f"{command} {mode} {recovery} call {at}: {e!r}\n"[:600])


def sweep(tmp_path, tmp_path_factory, command, mode, recovery, shard):
    """One shard of the boundaries of `command`, spread over worker processes."""
    calls = mapped(command, tmp_path_factory)
    mine = states(calls, mode)[shard::SHARDS]
    codes = done(
        [
            fresh(sweep_job, str(tmp_path), command, mine[w::WORKERS], mode, recovery, w)
            for w in range(WORKERS)
        ]
    )
    failures = tmp_path / "failures"
    assert not failures.exists(), failures.read_text()[:4000]
    assert codes == [0] * WORKERS
    return len(calls)


@pytest.mark.parametrize("command", ["move", "undo"])
def test_the_sweep_covers_every_boundary(tmp_path_factory, command):
    """Every call is run or is, on the disk, the same as one that is run."""
    calls = mapped(command, tmp_path_factory)
    assert len(calls) > 100 and {"os.mkdir", "rename", "datafs.append"} <= {c[0] for c in calls}
    assert states(calls, "before") == list(range(len(calls)))
    run_after, run_kill = set(states(calls, "after")), states(calls, "kill")
    once = [i for i, c in enumerate(calls) if c[1]]
    # "after": run, or raised by itself, or the same as "before" (which runs all of them)
    assert all(
        i in run_after or raised or not changed for i, (_, raised, changed) in enumerate(calls)
    )
    assert not once or once[0] in run_after and once[0] in run_kill
    for i, (_, raised, _) in enumerate(calls):
        if raised or i in run_kill:
            continue
        before = max(k for k in run_kill if k < i and not calls[k][1])
        assert not any(c[2] for c in calls[before + 1 : i + 1]), i


@pytest.mark.timeout(300)
@pytest.mark.parametrize("shard", range(SHARDS))
@pytest.mark.parametrize("mode", ["before", "after", "kill"])
@pytest.mark.parametrize(("command", "recovery"), [
    ("move", "again"), ("move", "undo"), ("undo", "undo"),
])  # fmt: skip
def test_a_stop_at_any_call_loses_and_doubles_nothing(
    tmp_path, tmp_path_factory, command, recovery, mode, shard
):
    """Row 5 and T22."""
    assert sweep(tmp_path, tmp_path_factory, command, mode, recovery, shard) > 100
