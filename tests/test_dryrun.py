"""The dry run of `move` and `undo` says what the confirmed run then does: random small trees
and histories, from a fixed list of seeds."""

import os
import random

import pytest
from test_apply import World

from tidyfold import fsguard, review

FILES = (
    "a.txt", "b.txt", "x.jpg", "urlaub.bin",
    "Inbox/d.txt", "Inbox/x.jpg", "Inbox/Sub/e.txt", "Inbox/Sub/Deep/a.txt",
    "Medien/x.jpg", "Medien/alt.jpg",
    "Fotos/x.jpg", "Fotos/urlaub.bin",
    "Alt/a.txt",
)  # fmt: skip
OPENABLE = ("Inbox", "Inbox/Sub", "Inbox/Sub/Deep", "Fotos", "Alt")
TARGETS = ("Dokumente", "Medien", "Software", "Medien/Fotos")


@pytest.fixture
def world(tmp_path, capfd, monkeypatch):
    return World(tmp_path, capfd, monkeypatch)


class History:
    def __init__(self, world, seed):
        self.world, self.rng = world, random.Random(seed)
        self.runs: list = []
        self.said: list[str] = []
        self.counted = 0

    def put_some(self, at_least=1):
        for rel in self.rng.sample(FILES, self.rng.randint(at_least, 6)):
            path = self.world.target / rel
            if not path.exists() and all(not p.is_file() for p in path.parents):
                self.world.put(rel, f"{rel} {self.rng.random()}")
                self.said.append(f"put {rel}")

    def new_run(self):
        world = self.world
        world.run = world.start()
        self.runs.append(world.run)
        self.said.append(f"run {len(self.runs)}")
        for rel in OPENABLE:
            if (world.target / rel).is_dir() and self.rng.random() < 0.7:
                world.answer(rel, "open")
                self.said.append(f"open {rel}")
        if self.rng.random() < 0.5:
            world.subcategories()
            self.said.append("subcategories")

    def plan(self):
        world = self.world
        try:
            world.plan()
            rows = review.effective_rows(world.run)
            for row in self.rng.sample(rows, min(len(rows), self.rng.randint(0, 3))):
                whole = ["--whole"] if row.kind == "dir" else []
                to = self.rng.choice(TARGETS)
                try:
                    world.cli("answer", world.run.id, "--row", str(row.n), *whole, "--to", to)
                    self.said.append(f"answer {row.src} {to} {whole}")
                except AssertionError:
                    pass  # not an answer this row can take
            world.approve()
            self.said.append("plan")
        except AssertionError:
            self.said.append("plan: nothing to approve")

    def both(self, command):
        """Dry run, then the confirmed run: the same words."""
        run = getattr(self.world, command)
        dry = run(confirm=False)
        real = run()
        for got in (dry, real):
            del got["seconds"], got["dry_run"]
        self.said.append(f"{command} {real}")
        assert dry == real, "\n".join([*self.said, f"dry  {dry}", f"real {real}"])
        self.counted += real.get("moved", 0) + real.get("moved_back", 0)

    def stop_a_restore(self):
        real = fsguard.restore_dir

        def stops(fd, name, mode):
            os.mkdir(name, 0o700, dir_fd=fd)
            raise KeyboardInterrupt

        self.world.monkeypatch.setattr(fsguard, "restore_dir", stops)
        try:
            self.world.undo()
        except AssertionError:
            self.said.append("undo stopped in a restore")
        finally:
            self.world.monkeypatch.setattr(fsguard, "restore_dir", real)

    def meddle(self):
        """The user changes something between two commands."""
        world = self.world
        files = sorted(p for p in world.target.rglob("*") if p.is_file())
        how = self.rng.choice(("put", "remove", "edit", "nothing"))
        if how == "put":
            self.put_some()
        elif files and how == "remove":
            path = self.rng.choice(files)
            os.rename(path, world.tmp / f"gone{len(self.said)}")
            self.said.append(f"remove {path.relative_to(world.target)}")
        elif files and how == "edit":
            path = self.rng.choice(files)
            path.write_text("edited")
            self.said.append(f"edit {path.relative_to(world.target)}")

    def play(self):
        self.put_some(at_least=3)
        self.new_run()
        self.plan()
        self.both("move")
        for _ in range(self.rng.randint(2, 5)):
            step = self.rng.choice(("undo", "move", "replan", "second", "stop"))
            self.meddle()
            if step == "second":
                self.new_run()
                self.plan()
                self.both("move")
            elif step == "replan":
                self.plan()
                self.both("move")
            elif step == "stop":
                self.stop_a_restore()
                self.both("undo")
            else:
                self.both(step)
            self.world.run = self.rng.choice(self.runs)
        for run in reversed(self.runs):
            self.world.run = run
            self.both("undo")


@pytest.mark.timeout(60)
@pytest.mark.parametrize("seed", range(60))
def test_dry_run_says_what_the_confirmed_run_does(world, seed):
    history = History(world, seed)
    history.play()
    # null control: a history that moves nothing would prove nothing
    assert history.counted > 0 or seed in NOTHING_MOVES, "\n".join(history.said)


NOTHING_MOVES: frozenset[int] = frozenset()
