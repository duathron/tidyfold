"""The journal: line shapes, strict reading, `settle` per op, `effects`."""

import errno
import os
import stat
import sys
from types import SimpleNamespace

import pytest
from test_volume import images  # noqa: F401 (a fixture)

from tidyfold import fsguard, journal, run, view, volume


@pytest.fixture
def target(tmp_path):
    path = tmp_path / "target"
    path.mkdir()
    return path


@pytest.fixture
def root_fd(target):
    fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
    yield fd
    os.close(fd)


class Memory:
    """A `Journal` without a run: what a dry run holds."""

    def __init__(self, root_fd, *entries):
        self.root_fd, self.entries = root_fd, list(entries)

    def add(self, entry):
        self.entries.append(entry)


def ident(path):
    st = os.lstat(path)
    return {
        "dev": st.st_dev,
        "ino": st.st_ino,
        "size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
    }


def move_line(path, src="a", dst="d/a", op="move", state="intent"):
    return journal.record(op, state, src=src, dst=dst, kind="file", **ident(path))


def settled(root_fd, entry):
    log = Memory(root_fd, entry)
    left = journal.settle(log)
    if left:
        assert log.entries == [entry]
        return "open"
    assert log.entries[1] == {**entry, **log.entries[1]}
    return log.entries[1]["state"]


# move and undo_move


@pytest.mark.parametrize(("where", "move", "back"), [
    (("a",), "failed", "done"),
    (("d/a",), "done", "failed"),
    ((), "open", "open"),
    (("a", "d/a"), "open", "open"),
])  # fmt: skip
def test_settle_move_looks_at_both_places(target, root_fd, where, move, back):
    (target / "d").mkdir()
    (target / "x").write_text("x")
    entry = move_line(target / "x")
    for rel in where:
        os.link(target / "x", target / rel)
    assert settled(root_fd, entry) == move
    assert settled(root_fd, {**entry, "op": "undo_move"}) == back


def test_settle_does_not_trust_another_object_at_the_destination(target, root_fd):
    (target / "d").mkdir()
    (target / "x").write_text("x")
    entry = move_line(target / "x")
    (target / "d" / "a").write_text("x")  # same content, another file
    assert settled(root_fd, entry) == "open"


def test_settle_behind_a_symlink_cannot_tell(target, root_fd):
    (target / "a").write_text("x")
    entry = move_line(target / "a")
    os.symlink("elsewhere", target / "d")
    assert settled(root_fd, entry) == "open"


# folders


def folder_line(path, op, **more):
    st = os.lstat(path) if path is not None else None
    ids = {"dev": st.st_dev, "ino": st.st_ino, "mode": 0o755} if st else {}
    where = {"dst": "f"} if op in ("mkdir", "undo_mkdir") else {"src": "f"}
    return journal.record(op, **{**ids, **where, **more})


def test_settle_mkdir_claims_only_an_empty_folder(target, root_fd):
    entry = folder_line(None, "mkdir")
    assert settled(root_fd, entry) == "failed"
    (target / "f").mkdir()
    (target / "f" / ".DS_Store").write_text("")
    log = Memory(root_fd, entry)
    journal.settle(log)
    st = os.lstat(target / "f")
    assert (log.entries[1]["state"], log.entries[1]["ino"]) == ("done", st.st_ino)
    (target / "f" / "theirs").write_text("")
    assert settled(root_fd, entry) == "failed"


@pytest.mark.parametrize("op", ["rmdir", "undo_mkdir"])
def test_settle_removal(target, root_fd, op):
    (target / "f").mkdir()
    entry = folder_line(target / "f", op)
    assert settled(root_fd, entry) == "failed"
    assert settled(root_fd, {**entry, "ino": entry["ino"] + 1}) == "open"
    os.rmdir(target / "f")
    assert settled(root_fd, entry) == "done"


def test_settle_restore(target, root_fd):
    entry = journal.record("undo_rmdir", src="f", dev=1, ino=2, mode=0o700)
    assert settled(root_fd, entry) == "failed"
    (target / "f").mkdir()
    os.chmod(target / "f", 0o755)
    assert settled(root_fd, entry) == "failed"  # reported by undo, not removed
    os.chmod(target / "f", 0o700)
    assert settled(root_fd, entry) == "done"


def test_settle_ds_store(target, root_fd):
    (target / "f").mkdir()
    (target / "f" / ".DS_Store").write_text("")
    entry = journal.record("ds_store", src="f/.DS_Store", dev=1, ino=2, kind="file")
    assert settled(root_fd, entry) == "failed"
    os.unlink(target / "f" / ".DS_Store")
    assert settled(root_fd, entry) == "done"


def test_a_closed_intent_is_not_settled_again(target, root_fd):
    entry = folder_line(None, "mkdir")
    log = Memory(root_fd, entry, {**entry, "state": "failed"})
    assert journal.pending(log.entries) == []


@pytest.mark.parametrize(("where", "op", "wanted"), [
    ("d/a", "move", "done"),
    ("a", "move", "failed"),
    ("a", "undo_move", "done"),
    ("d/a", "undo_move", "failed"),
])  # fmt: skip
def test_settle_entry_edited_in_place_since(target, root_fd, where, op, wanted):
    (target / "d").mkdir()
    (target / where).write_text("x")
    entry = move_line(target / where, op=op)
    with open(target / where, "a") as f:
        f.write("more")
    assert settled(root_fd, entry) == wanted
    # the line keeps the planned size and time, so undo sees the edit
    other = "a" if where == "d/a" else "d/a"
    (target / other).write_text("another")
    assert settled(root_fd, entry) == "open"


def test_open_intent_cannot_be_hidden_by_a_later_one(target, root_fd):
    entry = journal.record("move", src="a", dst="d/a", dev=1, ino=2, size=0, mtime_ns=0)
    log = Memory(root_fd, entry)
    with pytest.raises(journal.Unsettled):
        journal.change(log, {**entry, "ino": 3}, None)
    assert log.entries == [entry]
    journal.change(log, {**entry, "dst": "e/a"}, None)  # other paths: its own matter
    assert journal.pending(log.entries) == [entry]


@pytest.mark.parametrize("op", ["rmdir", "undo_rmdir"])
def test_a_removed_folder_needs_its_mode(op):
    line = journal.record(op, src="a", dev=1, ino=2, mode=0o700)
    assert journal.parse(line).mode == 0o700
    with pytest.raises(journal.JournalError):
        journal.parse({**line, "mode": None})


@pytest.mark.parametrize("own", [True, False])
def test_settle_claims_only_an_own_folder(target, root_fd, monkeypatch, own):
    (target / "f").mkdir()
    if not own:
        other = os.geteuid() + 1
        monkeypatch.setattr(os, "geteuid", lambda: other)
    entry = journal.record("mkdir", dst="f")
    assert settled(root_fd, entry) == ("done" if own else "failed")


def test_a_file_at_the_place_of_a_removed_folder_is_not_the_folder(target, root_fd):
    (target / "f").write_text("x")
    mode = stat.S_IMODE(os.lstat(target / "f").st_mode)
    entry = journal.record("undo_rmdir", src="f", dev=1, ino=2, mode=mode)
    assert settled(root_fd, entry) == "failed"


def test_the_ctime_of_a_line_is_a_number():
    line = journal.record("rmdir", src="a", dev=1, ino=2, mode=0o700)
    assert journal.parse({**line, "ctime_ns": 5}).ctime_ns == 5
    for bad in ("5", None):
        with pytest.raises(journal.JournalError):
            journal.parse({**line, "ctime_ns": bad})


def test_virtual_steps(target, root_fd):
    (target / "a").write_text("x")
    below = journal.Below(root_fd, virtual=True)
    below.mkdir("n", 0o750)
    assert stat.S_IMODE(below.lookup("n").st_mode) == 0o750
    below.move("a", "n/b")
    assert below.lookup("a") is None and below.lookup("n/b") is not None
    assert below.listing("") == ["n"] and below.listing("n") == ["b"]
    below.remove("n/b")
    assert below.lookup("n/b") is None and below.listing("n") == []
    assert os.listdir(target) == ["a"]


@pytest.mark.parametrize("ignores", [False, True])
@pytest.mark.parametrize(
    ("name", "other"), [("new", "NEW"), ("Stra\u00dfe", "STRASSE")], ids=["case", "sharp-s"]
)
def test_virtual_names_are_equal_as_on_the_volume(
    target, root_fd, monkeypatch, ignores, name, other
):
    monkeypatch.setattr(journal, "_ignores_case", lambda fd: ignores)
    (target / "old").write_text("x")
    below = journal.Below(root_fd, virtual=True)
    below.move("old", name)
    assert (below.lookup(other) is not None) == ignores
    assert below.lookup("old") is None
    below.remove(other)
    assert (below.lookup(name) is None) == ignores
    assert below.listing("") == ([] if ignores else [name])


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS ignores the Unicode form")
def test_virtual_names_ignore_the_unicode_form_on_macos(target, root_fd, monkeypatch):
    for ignores in (False, True):
        monkeypatch.setattr(journal, "_ignores_case", lambda fd, ignores=ignores: ignores)
        below = journal.Below(root_fd, virtual=True)
        below.mkdir("\u00e9", 0o700)
        assert below.lookup("e\u0301") is not None


@pytest.mark.parametrize("platform", [sys.platform, "linux"])
def test_the_volume_is_asked_about_case(target, root_fd, monkeypatch, platform):
    (target / "name").write_text("x")
    wanted = os.path.exists(target / "NAME")
    monkeypatch.setattr(journal, "sys", SimpleNamespace(platform=platform))
    assert journal._ignores_case(root_fd) is wanted


def test_two_spellings_of_a_virtual_folder_are_one(target, root_fd):
    (target / "d").mkdir()
    (target / "a").write_text("x")
    if not (target / "D").exists():
        pytest.skip("this volume tells the spellings apart")
    below = journal.Below(root_fd, virtual=True)
    below.move("a", "D/b")
    assert below.lookup("d/b") is not None and below.listing("d") == ["b"]


def test_seen_at_names_only_the_entry_itself(target, root_fd):
    (target / "a").write_text("x")
    (target / "b").write_text("x")
    st = os.lstat(target / "a")
    assert journal.seen_at(root_fd, root_fd, "a", st.st_dev, st.st_ino) == "a"
    assert journal.seen_at(root_fd, root_fd, "b", st.st_dev, st.st_ino) is None


@pytest.mark.parametrize(
    ("fs", "one", "two"),
    [
        ("Case-sensitive APFS", ["\u00e9"], ["A"]),
        ("HFS+", ["\u00e9", "A"], ["stra\u00dfe", "\ufb01x"]),
        ("APFS", ["\u00e9", "A", "stra\u00dfe", "\ufb01x"], []),
    ],
)
def test_folding_on_real_volumes(images, tmp_path, fs, one, two):  # noqa: F811
    """`one`: names that the volume treats as one with their other spelling; `two`: not."""
    other = {"\u00e9": "e\u0301", "A": "a", "stra\u00dfe": "STRASSE", "\ufb01x": "fix"}
    at = tmp_path / "mnt"
    images.attach(images.make("one", fs), at)
    for name in one + two:
        (at / name).write_text("x")
    fd = os.open(at, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fold = journal.folding(fd)
        assert volume.file_system(fd) == (b"hfs" if fs == "HFS+" else b"apfs")
    finally:
        os.close(fd)
    for name in one + two:
        same = (at / other[name]).exists()
        assert same == (name in one), name
        assert (fold(name) == fold(other[name])) == same, name


# effects


def test_effects_are_what_no_undo_took_back():
    def done(op, **kw):
        return journal.record(op, "done", dev=1, ino=2, **kw)

    made = done("mkdir", dst="d")
    moved = done("move", src="a", dst="d/a")
    removed = done("rmdir", src="o", mode=0o755)
    log = [made, moved, removed, {**moved, "state": "failed"}]
    assert journal.effects(log) == [made, moved, removed]
    log += [done("undo_rmdir", src="o", mode=0o755), {**moved, "op": "undo_move"}]
    assert journal.effects(log) == [made]
    assert journal.effects([*log, done("undo_mkdir", dst="d")]) == []


# strict reading


GOOD = journal.record("move", src="a", dst="d/a", dev=1, ino=2, size=3, mtime_ns=4)


@pytest.mark.parametrize("change", [
    {"op": "delete"}, {"state": "maybe"}, {"src": "../a"}, {"src": None}, {"dst": "/etc/x"},
    {"dst": "d//a"}, {"dev": "1"}, {"ino": True}, {"size": None}, {"whole": 1}, {"kind": "x"},
    {"extra": 1}, {"time": 0},
])  # fmt: skip
def test_a_line_of_another_shape_is_refused(change):
    with pytest.raises(journal.JournalError):
        journal.parse({**GOOD, **change})
    journal.parse(GOOD)


def test_mkdir_needs_the_identity_only_when_done():
    journal.parse(journal.record("mkdir", dst="d"))
    with pytest.raises(journal.JournalError):
        journal.parse(journal.record("mkdir", "done", dst="d"))


# the file


def make_run(tmp_path, target):
    st = os.stat(target)
    from tidyfold import cli

    return run.create(
        cli.data_dir(), str(target), (st.st_dev, st.st_ino), overrides={}, private=False
    )


def test_dry_run_journal_writes_nothing(tmp_path, target, root_fd):
    state = make_run(tmp_path, target)
    log = journal.Journal(state, root_fd, write=False)
    log.add(GOOD)
    assert log.entries == [GOOD] and state.read_journal() == []
    assert not (state.root / state.rel / "private" / "journal.jsonl").exists()


def test_damaged_journal_stops_and_stays(tmp_path, target, root_fd):
    state = make_run(tmp_path, target)
    journal.Journal(state, root_fd, write=True).add(GOOD)
    path = state.root / state.rel / "private" / "journal.jsonl"
    with open(path, "ab") as f:
        f.write(b"nonsense\n")
    before = path.read_bytes()
    for write in (False, True):
        with pytest.raises(run.RunError):
            journal.Journal(state, root_fd, write=write)
    assert path.read_bytes() == before and os.listdir(path.parent).count("journal.jsonl") == 1


def test_foreign_shape_in_a_valid_file_stops(tmp_path, target, root_fd):
    state = make_run(tmp_path, target)
    state.open_journal().append({"op": "move"})
    with pytest.raises(journal.JournalError):
        journal.Journal(state, root_fd, write=False)


# change


def test_change_writes_intent_before_and_done_after(root_fd):
    log = Memory(root_fd)
    entry = journal.record("mkdir", dst="d")

    def act():
        assert log.entries == [entry]
        return {"dev": 1, "ino": 2}

    done = journal.change(log, entry, act)
    assert log.entries == [entry, done] and (done["state"], done["ino"]) == ("done", 2)


def test_change_asks_the_folder_after_an_os_error(target, root_fd):
    (target / "d").mkdir()
    (target / "a").write_text("x")
    entry = move_line(target / "a")

    def moved_then_failed():
        os.rename(target / "a", target / "d" / "a")
        raise OSError(errno.EIO, "io")

    log = Memory(root_fd)
    with pytest.raises(OSError, match="io"):
        journal.change(log, entry, moved_then_failed)
    assert log.entries[-1]["state"] == "done"


@pytest.mark.parametrize(("error", "state"), [
    (FileExistsError(errno.EEXIST, "x"), "failed"),
    (PermissionError(errno.EPERM, "x"), "failed"),
    (view.UserError("x"), "failed"),
])  # fmt: skip
def test_change_journals_a_failure(root_fd, error, state):
    log = Memory(root_fd)

    def act():
        raise error

    with pytest.raises(type(error)):
        journal.change(log, journal.record("mkdir", dst="d"), act)
    assert log.entries[-1]["state"] == state


def test_change_not_durable_is_done_and_stops(root_fd):
    log = Memory(root_fd)

    def act():
        raise fsguard.NotDurable

    with pytest.raises(journal.Stopped):
        journal.change(log, journal.record("mkdir", dst="d"), act, after=lambda: {"ino": 7})
    assert (log.entries[-1]["state"], log.entries[-1]["ino"]) == ("done", 7)


def test_change_not_durable_without_identity_leaves_the_intent_open(root_fd):
    log = Memory(root_fd)

    def act():
        raise fsguard.NotDurable

    with pytest.raises(journal.Stopped):
        journal.change(log, journal.record("mkdir", dst="d"), act, after=dict)
    assert len(log.entries) == 1
