"""A14b: what gets approved, what the dialog shows and what `ready` accepts.

No test shows a dialog: `approve.dialog` or `subprocess.run` is replaced; the two tests that run
the real `osascript` give it a script without `display dialog`, or only compile.
"""

import json
import subprocess
import sys
from dataclasses import fields, replace
from types import SimpleNamespace

import pytest
from test_review import World, model, no_dialog  # noqa: F401

from tidyfold import approve, plan, review, run


@pytest.fixture
def world(tmp_path, capfd):
    w = World(tmp_path, capfd)
    for name in ("a.txt", "b.jpg", "geheim-ding.bin"):
        w.put(name)
    w.put("ordner-geheim/eins")
    w.plan(model(pct=10, yes=10))
    return w


def platform(monkeypatch, name):
    monkeypatch.setattr(approve, "sys", SimpleNamespace(platform=name))


class Clicked:
    """Stands in for `approve.dialog`."""

    def __init__(self, monkeypatch, answer=True, meanwhile=None):
        platform(monkeypatch, "darwin")
        self.texts = []
        self.answer, self.meanwhile = answer, meanwhile
        monkeypatch.setattr(approve, "dialog", self)

    def __call__(self, text):
        self.texts.append(text)
        if self.meanwhile:
            self.meanwhile()
        return self.answer


def approved(world):
    return [r.src for r in review.effective_rows(world.run) if approve.ready(world.run, r)]


def approve_run(world, *argv, rc=0):
    return world.cli("approve", world.run.id, *argv, rc=rc)


def record(world):
    return json.loads(world.private("approval.json").read_text())


MOVABLE = ["a.txt", "b.jpg", "geheim-ding.bin"]  # the unclear folder asks


def test_nothing_is_ready_without_approval(world):
    assert approved(world) == []
    assert not world.private("approval.json").exists()


def test_dialog_yes_approves_the_movable_rows(world, monkeypatch):
    clicked = Clicked(monkeypatch)
    got = approve_run(world)
    assert got["approved"] is True and (got["rows"], got["method"]) == (3, "dialog")
    assert approved(world) == MOVABLE
    saved = record(world)
    assert set(saved) == {"format", "time", "method", "hash", "digests"}
    assert saved["hash"] == got["hash"] and len(saved["digests"]) == 3
    assert world.private("approval.json").stat().st_mode & 0o777 == 0o600
    text = clicked.texts[0]
    assert "Move 3 files and 0 folders?" in text and "1  to  _Unklar" in text
    assert "Unsure entries: 1" in text and got["hash"][:12] in text
    assert "geheim" not in text and str(world.target) not in text and ".txt" not in text


@pytest.mark.parametrize("answer", [False, None, "Approve", 1])
def test_only_true_approves(world, monkeypatch, answer):
    Clicked(monkeypatch, answer)
    assert approve_run(world, rc=5)["approved"] is False
    assert approved(world) == [] and record(world)["method"] == "cleared"


def test_list_changed_while_the_dialog_was_open(world, monkeypatch):
    Clicked(monkeypatch, meanwhile=lambda: (world.target / "a.txt").write_text("changed now"))
    assert "changed" in approve_run(world, rc=5)["reason"]
    assert approved(world) == []
    Clicked(monkeypatch, meanwhile=lambda: None)
    assert approve_run(world)["rows"] == 2  # null control: unchanged, the stale file left out
    assert approved(world) == ["b.jpg", "geheim-ding.bin"]


def test_colliding_rows_are_not_approved(world, monkeypatch):
    world.put("Dokumente/a.txt")
    Clicked(monkeypatch)
    assert approve_run(world)["rows"] == 2
    (world.target / "Dokumente" / "a.txt").rename(world.tmp / "gone")
    assert approved(world) == ["b.jpg", "geheim-ding.bin"]


def test_nothing_movable(world, monkeypatch):
    clicked = Clicked(monkeypatch)
    for name in MOVABLE:
        world.answer("--row", world.n(name), "--skip")
    assert "nothing to approve" in approve_run(world, rc=2)
    assert clicked.texts == []


@pytest.mark.parametrize("answer", [["--skip"], ["--to", "Software"]])
def test_answer_after_approval(world, monkeypatch, answer):
    """T19; D-3: the unchanged rows stay approved."""
    Clicked(monkeypatch)
    approve_run(world)
    world.answer("--row", world.n("a.txt"), *answer)
    assert approved(world) == ["b.jpg", "geheim-ding.bin"]


def test_file_changed_after_approval(world, monkeypatch):
    Clicked(monkeypatch)
    approve_run(world)
    (world.target / "a.txt").write_text("changed after approval")
    world.plan(model(pct=10, yes=10))
    assert approved(world) == ["b.jpg", "geheim-ding.bin"]


def test_skip_is_never_ready_even_if_its_digest_is_stored(world, monkeypatch):
    Clicked(monkeypatch)
    approve_run(world)
    row = world.rows()["a.txt"]
    for how, dst in (("skip", "Dokumente"), ("ask", "Dokumente"), ("manual", None)):
        unfit = replace(row, how=how, dst=dst)
        saved = record(world) | {"digests": [approve.digest(world.run, unfit)]}
        world.private("approval.json").write_text(json.dumps(saved))
        assert not approve.ready(world.run, unfit)
    saved["digests"] = [approve.digest(world.run, row)]
    world.private("approval.json").write_text(json.dumps(saved))
    assert approve.ready(world.run, row)


def test_clear_empties_the_approval(world, monkeypatch):
    """T21: after `clear`, as `undo` calls it, nothing is approved."""
    Clicked(monkeypatch)
    approve_run(world)
    assert approved(world) == MOVABLE
    bare = run.load_for_undo(world.root, world.run.id)
    approve.clear(world.root, bare)
    assert approved(world) == [] and record(world)["digests"] == []


@pytest.mark.parametrize(
    "damage",
    [
        lambda r: b"",
        lambda r: b"{",
        lambda r: b"[]",
        lambda r: {**r, "format": 2},
        lambda r: {**r, "format": True},
        lambda r: {**r, "method": "guess"},
        lambda r: {**r, "extra": 1},
        lambda r: {k: v for k, v in r.items() if k != "time"},
        lambda r: {**r, "digests": "".join(r["digests"])},
        lambda r: {**r, "digests": [*r["digests"], 1]},
        None,
    ],
)
def test_damaged_or_foreign_approval_is_not_ready(world, monkeypatch, damage):
    Clicked(monkeypatch)
    approve_run(world)
    path = world.private("approval.json")
    if damage is None:
        path.rename(world.tmp / "real.json")
        path.symlink_to(world.tmp / "real.json")
    else:
        made = damage(record(world))
        path.write_bytes(made if isinstance(made, bytes) else json.dumps(made).encode())
    assert approved(world) == []


# -- the hash and the platforms ---------------------------------------------------------------


def test_hash_approval_outside_macos(world, monkeypatch):
    platform(monkeypatch, "linux")
    monkeypatch.setattr(approve, "dialog", lambda text: pytest.fail("no dialog outside macOS"))
    listed = world.review()["hash"]
    assert approve_run(world, rc=5)["approved"] is False
    assert approve_run(world, "--hash", "0" * 64, rc=5)["approved"] is False
    assert approve_run(world, "--hash", listed[:12], rc=5)["approved"] is False
    assert approved(world) == []
    assert approve_run(world, "--hash", listed)["method"] == "hash"
    assert approved(world) == MOVABLE


def test_macos_refuses_the_hash(world, monkeypatch):
    """T26."""
    listed = world.review()["hash"]
    clicked = Clicked(monkeypatch)
    assert "dialog" in approve_run(world, "--hash", listed, rc=2)
    assert clicked.texts == [] and approved(world) == []
    platform(monkeypatch, "linux")
    approve_run(world, "--hash", listed)
    assert approved(world) == MOVABLE  # null control
    platform(monkeypatch, "darwin")
    assert approved(world) == []


def test_hash_changes_with_every_field_of_the_digest(world):
    """The field list comes from the dataclass: a new field needs a decision here."""
    other = {"level", "n", "folder", "pct", "sure", "reason", "problem"}
    every = {f.name for f in fields(plan.Row)}
    assert every == set(approve.DIGEST_FIELDS) | other
    assert not set(approve.DIGEST_FIELDS) & other
    row = world.rows()["a.txt"]
    before = review.list_hash(world.run, [row])
    for name in every:
        value = getattr(row, name)
        if isinstance(value, bool):
            new = not value
        elif isinstance(value, int) or value is None:
            new = (value or 0) + 1
        else:
            new = value + "x"
        after = review.list_hash(world.run, [replace(row, **{name: new})])
        assert (after != before) is (name not in other), name
    moved = replace(world.run, key=(world.run.key[0], world.run.key[1] + 1))
    assert review.list_hash(moved, [row]) != before
    assert review.list_hash(world.run, [row, row]) != before


def test_list_hash_ignores_the_order(world):
    rows = list(world.rows().values())
    assert review.list_hash(world.run, rows) == review.list_hash(world.run, rows[::-1])


# -- the dialog -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("done", "expected"),
    [
        ((0, b"Approve\n"), True),
        ((0, b"Cancel\n"), False),
        ((0, b"timeout\n"), False),
        ((0, b""), False),
        ((0, b"Approve\nmore"), False),
        ((1, b"Approve\n"), False),
        ((-9, b""), False),
        (subprocess.TimeoutExpired("x", 1), False),
        (FileNotFoundError(), False),
        (PermissionError(), False),
    ],
)
def test_dialog_result(monkeypatch, done, expected):
    seen = {}

    def fake(argv, **kwargs):
        seen.update(argv=argv, **kwargs)
        if isinstance(done, Exception):
            raise done
        return subprocess.CompletedProcess(argv, done[0], stdout=done[1])

    monkeypatch.setattr(approve.subprocess, "run", fake)
    assert approve.dialog("some text") is expected
    assert seen["argv"] == ["/usr/bin/osascript", "-e", approve._SCRIPT, "some text"]
    assert seen["stderr"] == subprocess.DEVNULL and seen["timeout"] > 300
    assert "shell" not in seen


def test_script_keeps_cancel_as_the_way_out():
    script = approve._SCRIPT
    assert 'default button "Cancel" cancel button "Cancel"' in script
    assert "giving up after 300" in script and "if gave up of reply" in script
    assert "item 1 of argv" in script


def test_long_list_and_odd_names_in_the_message(world):
    row = world.rows()["a.txt"]
    rows = [replace(row, dst=f"K{i:02}") for i in range(17)]
    text = approve.message(world.run, rows, "ab" * 32)
    assert all(f"K{i:02} (1)" in text for i in range(17)) and "more" not in text
    text = approve.message(world.run, [replace(row, dst="a\nb\u202ec")], "ab" * 32)
    assert "1  to  a?b?c" in text


mac_only = pytest.mark.skipif(sys.platform != "darwin", reason="needs /usr/bin/osascript")

NASTY = 'Move "x" \\ " & (do shell script "echo no") & " \\n end run'


@mac_only
def test_real_osascript_takes_the_text_as_data():
    """The script only returns its argument: no dialog appears."""
    echo = "on run argv\nreturn item 1 of argv\nend run"
    done = subprocess.run(
        ["/usr/bin/osascript", "-e", echo, NASTY], capture_output=True, timeout=30, check=True
    )
    assert done.stdout.decode() == NASTY + "\n"
    # null control: the same text inside the script source is read as code
    pasted = f'return "{NASTY}"'
    done = subprocess.run(
        ["/usr/bin/osascript", "-e", pasted], capture_output=True, timeout=30, check=False
    )
    assert done.stdout.decode() != NASTY + "\n"


@mac_only
def test_the_real_script_compiles(tmp_path):
    out = str(tmp_path / "dialog.scpt")
    done = subprocess.run(
        ["/usr/bin/osacompile", "-o", out, "-e", approve._SCRIPT],
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr


# -- gate round 2 ------------------------------------------------------------------------------


@pytest.mark.parametrize("refusal", ["cancel", "nothing", "hash-on-macos", "unread-edits"])
def test_a_refusal_takes_an_earlier_yes_back(world, monkeypatch, refusal):
    Clicked(monkeypatch)
    approve_run(world)
    assert approved(world) == MOVABLE  # null control
    held = world.private("approval.json").read_bytes()
    if refusal == "cancel":
        Clicked(monkeypatch, answer=False)
        approve_run(world, rc=5)
    elif refusal == "unread-edits":
        world.review()
        path = world.private()
        path.write_text(path.read_text().replace('"to": "', '"to": "x', 1))
        approve_run(world, rc=2)
    elif refusal == "hash-on-macos":
        approve_run(world, "--hash", "x", rc=2)
    else:
        for row in review.ready_rows(review.check(world.run)):
            world.answer("--row", str(row.n), "--skip")
        world.private("approval.json").write_bytes(held)
        approve_run(world, rc=2)
    assert record(world)["digests"] == []


def test_the_yes_is_gone_before_the_dialog_shows(world, monkeypatch):
    Clicked(monkeypatch)
    approve_run(world)
    seen = []
    path = world.private("approval.json")  # read raw: json may not be parsed below approve
    Clicked(monkeypatch, meanwhile=lambda: seen.append(b'"digests": []' in path.read_bytes()))
    approve_run(world)
    assert seen == [True]


@pytest.mark.parametrize("count", [15, 16, 60])
def test_the_message_names_every_destination(world, count):
    row = world.rows()["a.txt"]
    rows = [replace(row, dst=f"K{i:02}") for i in range(count)]
    text = approve.message(world.run, [*rows, rows[0]], "ab" * 32)
    one_per_line = count <= 15
    assert ("2  to  K00" in text) is one_per_line and ("K00 (2)" in text) is not one_per_line
    for i in range(1, count):
        assert (f"1  to  K{i:02}" if one_per_line else f"K{i:02} (1)") in text
    assert max(len(line) for line in text.split("\n")) <= 40


@pytest.mark.parametrize("names_", ["many", "long"])
def test_a_message_too_long_for_a_screen_is_refused(world, monkeypatch, names_):
    row = world.rows()["a.txt"]
    if names_ == "many":
        rows = [replace(row, dst=f"Kategorie {i:03}") for i in range(200)]
    else:
        rows = [replace(row, dst=f"{i:02}" + "x" * 200) for i in range(12)]
    clicked = Clicked(monkeypatch)
    approve_run(world)
    monkeypatch.setattr(review, "ready_rows", lambda checked: rows)
    err = approve_run(world, rc=2)
    assert "approve in smaller parts by skipping rows" in err
    assert len(clicked.texts) == 1 and record(world)["digests"] == []


def test_a_skip_saved_while_the_dialog_is_open_is_not_approved(world, monkeypatch):
    world.review()
    path = world.private()

    def skip():
        text = path.read_bytes()
        path.write_bytes(text.replace(b'"to": "', b'"to": "x', 1))

    Clicked(monkeypatch, meanwhile=skip)
    assert "--from-file" in approve_run(world, rc=2)
    assert approved(world) == []


def test_the_sample_outside_macos_is_the_real_call(monkeypatch, tmp_path):
    platform(monkeypatch, "linux")
    assert approve._sample(tmp_path)[-1] == ["approve", "{run}", "--hash", "{hash}"]
