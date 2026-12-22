"""A16: the `undo` command, and row 5: a stop at every call of `move` and of `undo`."""

import contextlib
import errno
import json
import os
import signal
import stat
import sys

import pytest
from test_apply import (
    MAC,
    MOVED,
    World,
    full_world,
    same_tree,
    snapshot,
)

from tidyfold import approve, datafs, fsguard, lock, plan, protect, strictjson, taxonomy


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
    assert got["moved_back"] == 4 and got["left"] == [{"name": "Dokumente", "reason": "not_empty"}]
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
    assert {"name": "a.txt", "reason": reason} in got["left"]
    assert {"name": "Dokumente", "reason": "not_empty"} in got["left"] or kind == "vanished"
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
    assert {"name": "Medien/Fotos", "reason": "changed"} in got["left"] and fotos.is_dir()


def test_made_folder_with_a_tag_is_left(world):
    moved_world(world)
    folder = world.target / "Dokumente"
    if MAC:
        assert os.system(f"/usr/bin/xattr -w user.probe wert '{folder}'") == 0
    else:
        os.setxattr(folder, "user.probe", b"wert")
    got = world.undo()
    assert got["left"] == [{"name": "Dokumente", "reason": "not_empty"}] and folder.is_dir()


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
    assert {"name": "Inbox", "reason": "place_taken"} in got["left"]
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


def test_half_restored_folder_is_made_again_with_its_mode(world):
    start = moved_world(world)
    real = fsguard.restore_dir

    def stops_before_the_mode(fd, name, mode):
        os.mkdir(name, 0o700, dir_fd=fd)
        raise KeyboardInterrupt

    world.monkeypatch.setattr(fsguard, "restore_dir", stops_before_the_mode)
    world.undo(rc=130)
    world.monkeypatch.setattr(fsguard, "restore_dir", real)
    assert world.undo()["left"] == []
    same_tree(world.tree(), start, remade=("Inbox",))


def test_restore_that_could_not_set_the_mode_is_redone(world):
    start = moved_world(world)

    def fails(fd, mode):
        raise OSError(errno.EIO, "io")

    with world.monkeypatch.context() as patch:
        patch.setattr(os, "fchmod", fails)
        world.undo(rc=2)
    assert world.undo()["left"] == []
    same_tree(world.tree(), start, remade=("Inbox",))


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
    """Counts the calls made while the command holds the run, and fails call number `at`."""

    def __init__(self, at, mode):
        self.at, self.mode, self.count, self.on = at, mode, 0, False

    def wrap(self, real):
        def call(*args, **kwargs):
            if not self.on:
                return real(*args, **kwargs)
            here, self.count = self.count, self.count + 1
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
                setattr(module, name, self.wrap(getattr(module, name)))
        native = fsguard._native
        fsguard._native = lambda: self.wrap(native())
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


def check_moved(world, start):
    now = snapshot(world.target, probes=False)
    assert sorted(now) == MOVED, sorted(now)
    for rel, source in (
        ("Dokumente/a.txt", "a.txt"),
        ("Dokumente/Album", "Album"),
        ("Dokumente/Album/eins.bin", "Album/eins.bin"),
        ("Dokumente/d.txt", "Inbox/d.txt"),
        ("Medien", "Medien"),
        ("Medien/Fotos/x.jpg", "Medien/x.jpg"),
    ):
        assert now[rel][2:] == start[source][2:], rel


def scenario(folder, capture, command, at, mode, recovery):
    """Set a world up, stop `command` at call `at`, let the next call finish and compare."""
    folder.mkdir(parents=True)
    for name, path in (("HOME", folder / "home"), ("TIDYFOLD_DATA_DIR", folder / "data")):
        path.mkdir()
        os.environ[name] = str(path)
    world = World(folder, capture, pytest.MonkeyPatch())
    start = full_world(world)
    if command == "undo":
        world.move()
    count_file = folder / "count"

    def interrupted():
        inject = Inject(at, mode)
        inject.install()
        try:
            world.cli(command, str(world.target), "--run", world.run.id, "--confirm")
        except AssertionError:
            pass  # an injected error may end the command with a fixed text
        count_file.write_text(str(inject.count))

    code = forked(interrupted)
    assert code in (0, 77), code
    capture.readouterr()
    now = snapshot(world.target, probes=False)
    assert files(now) == files(start), "lost or doubled right after the stop"
    if command == "move" and recovery == "again":
        got = world.move()
        assert got["moved"] + got["already_done"] == 4 and got["left"] == [], got
        check_moved(world, start)
    got = world.undo()
    assert got["left"] == [], got
    same_tree(snapshot(world.target, probes=False), start, remade=("Inbox",))
    return int(count_file.read_text()) if code == 0 else None


WORKERS = 4
SHARDS = 8


def sweep(tmp_path, command, mode, recovery, shard):
    """One shard of all call indices of `command`, spread over worker processes."""
    total_file = tmp_path / "total"

    def quick_and_apart():
        # a stopped process loses no written data: syncing only costs time here
        datafs.durable_fsync = lambda fd: None
        lock._home = lambda: os.environ["HOME"]

    fake = tmp_path / "count"

    def count():
        quick_and_apart()
        capture = Capture(tmp_path)
        total_file.write_text(str(scenario(fake, capture, command, -1, "before", recovery)))

    assert forked(count) == 0, (tmp_path / "fd2").read_text()
    total = int(total_file.read_text())
    mine = range(shard, total, SHARDS)

    def worker(w):
        def work():
            folder = tmp_path / f"w{w}"
            folder.mkdir()
            capture = Capture(folder)
            quick_and_apart()
            approve.dialog = lambda text: True
            for at in mine[w::WORKERS]:
                try:
                    scenario(folder / str(at), capture, command, at, mode, recovery)
                except BaseException as e:  # noqa: BLE001 - reported by the parent
                    with open(tmp_path / "failures", "a") as f:
                        f.write(f"{command} {mode} {recovery} call {at}: {e!r}\n"[:600])

        return work

    pids = []
    for w in range(WORKERS):
        pid = os.fork()
        if pid == 0:
            code = 70
            try:
                _limit(280)
                worker(w)()
                code = 0
            finally:
                os._exit(code)
        pids.append(pid)
    codes = [os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for pid in pids]
    failures = tmp_path / "failures"
    assert not failures.exists(), failures.read_text()[:4000]
    assert codes == [0] * WORKERS
    return total


@pytest.mark.timeout(300)
@pytest.mark.parametrize("shard", range(SHARDS))
@pytest.mark.parametrize("mode", ["before", "after", "kill"])
@pytest.mark.parametrize(("command", "recovery"), [
    ("move", "again"), ("move", "undo"), ("undo", "undo"),
])  # fmt: skip
def test_a_stop_at_any_call_loses_and_doubles_nothing(tmp_path, command, recovery, mode, shard):
    """Row 5 and T22."""
    assert sweep(tmp_path, command, mode, recovery, shard) > 100
